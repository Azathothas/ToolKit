# SPDX-License-Identifier: 0BSD
"""Recover access rows for streamed requests when a listener dies before writing its final row."""

import json
import os
import secrets
import time
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path

import psutil
from filelock import Timeout

from .profile_locks import FileLock
from .errors import redact_text
from .fileio import _chmod_private, _ensure_private_dir, access_lines, append_access

ROUTES = {"responses": "/v1/responses", "chat": "/v1/chat/completions", "messages": "/v1/messages"}


# The same client request id may have several concurrent readers.
attempt_id = ContextVar("stream_log_attempt", default=None)


class StreamLog:
    def __init__(self, path):
        self.path = Path(path).expanduser()
        self.root = self.path.with_name(self.path.name + ".active")
        self.owner = self.root / f"{os.getpid()}-{psutil.Process().create_time()}"
        self.recover()

    @contextmanager
    def track(self, request_id, wire):
        if time.monotonic() >= self.next_scan:
            # A retiring generation can die after its replacement has already opened the log.
            self.recover()
        marker = self.owner / (secrets.token_hex(16) + ".json")
        created = False
        try:
            _ensure_private_dir(self.owner)
            # Recovery reads only dead owners. A unique marker can be written in place before admission.
            with open(marker, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
                created = True
                _chmod_private(marker)
                stream.write(json.dumps([redact_text(request_id), wire]).encode())
                # Recovery needs it after the end of this process, which the system outlives. So nothing waits for the disk.
        except OSError:
            # Access logging is best effort, including on a read-only volume.
            pass
        token = attempt_id.set(marker.stem)
        try:
            yield
        finally:
            attempt_id.reset(token)
            if created:
                with suppress(OSError):
                    marker.unlink(missing_ok=True)

    def recover(self):
        self.next_scan = time.monotonic() + 60
        if not self.root.is_dir():
            return
        # Several gateways may use one log. Only one should publish each abandoned row.
        with suppress(Timeout, OSError), FileLock(str(self.root / "recover.lock"), timeout=0):
            pending = []
            for owner in self.root.iterdir():
                if not owner.is_dir() or owner.is_symlink():
                    continue
                try:
                    pid, started = owner.name.split("-", 1)
                    proc = psutil.Process(int(pid))
                    if proc.create_time() == float(started) and proc.status() != psutil.STATUS_ZOMBIE:
                        continue
                except psutil.NoSuchProcess:
                    pass
                except (psutil.AccessDenied, ValueError):
                    continue
                pending.append(owner)
            if pending:
                self._finish_abandoned(pending)

    def _finish_abandoned(self, owners):
        markers = [marker for owner in owners for marker in owner.glob("*.json")]
        missing = {marker.stem for marker in markers}
        # Death can occur after appending a final row but before unlinking its marker.
        # Only scan when there are orphaned requests, and retain only their attempt ids.
        if missing:
            with suppress(FileNotFoundError):
                for line in access_lines(self.path):
                    if b'"stream_attempt"' in line:
                        with suppress(ValueError, TypeError, AttributeError, RecursionError):
                            missing.discard(json.loads(line).get("stream_attempt"))
        for marker in markers:
            with suppress(OSError, KeyError, ValueError, TypeError):
                if marker.stem in missing:
                    try:
                        request_id, wire = json.loads(marker.read_text(encoding="utf-8"))
                    except json.JSONDecodeError:
                        # This owner died before completing the marker and entering the request.
                        marker.unlink()
                        continue
                    row = dict(
                        ts=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                        req_id=redact_text(request_id),
                        method="POST",
                        path=ROUTES[wire],
                        stream=True,
                        stream_attempt=marker.stem,
                        error_code="stream_lost",
                        outcome="interrupted",
                        reason="listener_exited",
                        operator_action="Check the prior turn result before submitting again.",
                    )
                    append_access(self.path, (json.dumps(row) + "\n").encode())
                marker.unlink()
        for owner in owners:
            for tmp in owner.glob(".*.json.*.tmp"):
                with suppress(OSError):
                    tmp.unlink()
            with suppress(OSError):
                owner.rmdir()
