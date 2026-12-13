# SPDX-License-Identifier: 0BSD
"""Plane 3 codex exec-server JSON-RPC protocol decoder, policy guardrails, and daily JSONL recorder.

Writes redacted, structured events to `<log_dir>/exec-events-YYYY-MM-DD.jsonl`
(dir 0700, file 0600 on POSIX). Fixes all known protocol-decoding edge cases:
- Full secret/PII redaction on argv, stdin, output, URLs, and file previews
- Missing `seq` never poisons `last_seq` with MAX_INT
- Tracks `processId` in pending `process/read` request context
- Accurate base64 decoded byte counts (handling `=` padding)
- Bounded state eviction for exited processes and pending requests
- Optional guardrails: `--read-only-fs` and `--deny-cmd-regex`

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import base64
import collections
import datetime as dt
import json
import os
import re
import threading
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .analytics import STATE_DIR_NAME, _ensure_private_dir
from .errors import ValidationError, redact_text

EXEC_LOG_PREFIX = "exec-events-"
EXEC_LOG_SUFFIX = ".jsonl"
MAX_TEXT_PREVIEW_BYTES = 64 * 1024
MAX_TRACKED_EXITED_PROCS = 512
MAX_PENDING_REQUESTS = 4096

NOISE_RPC_METHODS: frozenset[str] = frozenset(
    {
        "fs/getMetadata",
        "fs/getMetadataBatch",
        "fs/watchMissing",
        "fs/canonicalize",
        "environment/status",
    }
)

READ_ONLY_FS_ALLOWED_METHODS: frozenset[str] = frozenset(
    {
        "fs/readFile",
        "fs/readBlock",
        "fs/getMetadata",
        "fs/getMetadataBatch",
        "fs/listDirectory",
        "fs/readDirectory",
        "fs/watchMissing",
        "fs/canonicalize",
        "fs/stat",
        "fs/open",
        "fs/close",
        "fs/walk",
        "fs/watch",
        "fs/unwatch",
    }
)


def default_exec_log_dir(codex_home: Path | None = None) -> Path:
    """Resolve the default directory for Plane 3 exec-recorder daily JSONL logs.

    When `codex_home` is explicitly provided, keeps logs strictly profile-isolated under
    `<codex_home>/.dot_bridge`. Global env overrides apply only when `codex_home` is None.
    """
    if codex_home is not None:
        return codex_home.expanduser().resolve() / STATE_DIR_NAME
    for env_key in ("DOT_BRIDGE_EXEC_LOG_DIR", "DOT_RECORDER_DIR"):
        raw = (os.environ.get(env_key) or "").strip()
        if raw:
            return Path(raw).expanduser().resolve()
    return Path.home() / ".codex" / STATE_DIR_NAME


def utc_now_ms_iso() -> str:
    now = dt.datetime.now(dt.UTC)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def decode_file_uri(raw: str | None) -> str | None:
    """Decode a `file://` URI cleanly on both Windows (`file:///C:/a%20b`) and POSIX."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if not text.lower().startswith("file://"):
        return text
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme.lower() != "file":
        return text
    path_part = parsed.path or ""
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        # UNC share file://server/share/path
        unc = urllib.parse.unquote(f"//{parsed.netloc}{path_part}")
        return unc.replace("/", "\\") if os.name == "nt" else unc
    # Handle Windows drive paths (/C:/foo or /c:/foo) uniformly even when tested on non-Windows.
    unquoted = urllib.parse.unquote(path_part)
    if len(unquoted) >= 3 and unquoted[0] == "/" and unquoted[2] == ":" and unquoted[1].isalpha():
        win_path = unquoted[1:]
        return win_path.replace("/", "\\") if os.name == "nt" else win_path
    if os.name == "nt":
        try:
            return urllib.request.url2pathname(path_part)
        except Exception:
            return unquoted
    return unquoted


def b64_decoded_byte_len(b64_str: str) -> int:
    """Compute exact decoded byte length of a base64 string (accounting for `=` padding)."""
    clean = "".join(b64_str.split())
    if not clean:
        return 0
    pad = 2 if clean.endswith("==") else (1 if clean.endswith("=") else 0)
    return max(0, (len(clean) * 3) // 4 - pad)


def _decode_b64_text(b64_str: str, *, max_bytes: int = MAX_TEXT_PREVIEW_BYTES) -> tuple[int, str | None]:
    clean = "".join(b64_str.split())
    if not clean:
        return 0, ""
    try:
        raw = base64.b64decode(clean, validate=False)
    except Exception:
        return b64_decoded_byte_len(clean), None
    total_len = len(raw)
    snippet = raw[:max_bytes]
    try:
        text = snippet.decode("utf-8", errors="replace")
    except Exception:
        return total_len, None
    return total_len, redact_text(text)


def _compact_event(ev: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in ev.items() if v is not None}


@dataclass
class ExecPolicyGuard:
    """Optional policy guardrails for Plane 3 exec-server proxy frames."""

    read_only_fs: bool = False
    deny_cmd_patterns: tuple[re.Pattern[str], ...] = ()

    @classmethod
    def from_options(
        cls,
        *,
        read_only_fs: bool = False,
        deny_cmd_regexes: list[str] | tuple[str, ...] = (),
    ) -> ExecPolicyGuard:
        compiled: list[re.Pattern[str]] = []
        for pat in deny_cmd_regexes:
            if not pat or not pat.strip():
                continue
            try:
                compiled.append(re.compile(pat))
            except re.error as exc:
                raise ValidationError(f"Invalid --deny-cmd-regex pattern {pat!r}: {exc}") from exc
        return cls(read_only_fs=bool(read_only_fs), deny_cmd_patterns=tuple(compiled))

    @property
    def is_active(self) -> bool:
        return bool(self.read_only_fs or self.deny_cmd_patterns)

    def check_request(self, obj: dict[str, Any]) -> str | None:
        """Return a deny reason string if this JSON-RPC request should be blocked, else None."""
        method = str(obj.get("method") or "")
        if not method:
            return None
        if self.read_only_fs and method.startswith("fs/") and method not in READ_ONLY_FS_ALLOWED_METHODS:
            return f"read_only_fs: blocked {method}"
        if self.deny_cmd_patterns and method == "process/start":
            params = obj.get("params") if isinstance(obj.get("params"), dict) else {}
            argv = params.get("argv")
            if isinstance(argv, list):
                cmd_str = " ".join(str(a) for a in argv)
            else:
                cmd_str = str(params.get("command") or "")
            for pat in self.deny_cmd_patterns:
                if pat.search(cmd_str):
                    return f"deny_cmd_regex: matched {pat.pattern!r}"
        return None


class DailyJsonlWriter:
    """Thread-safe daily-rotated JSONL writer (`exec-events-YYYY-MM-DD.jsonl`, mode 0600 POSIX)."""

    def __init__(self, log_dir: Path) -> None:
        self.log_dir = log_dir.expanduser().resolve()
        self._lock = threading.Lock()

    def path_for_date(self, day: dt.date | None = None) -> Path:
        d = day or dt.datetime.now(dt.UTC).date()
        return self.log_dir / f"{EXEC_LOG_PREFIX}{d.isoformat()}{EXEC_LOG_SUFFIX}"

    def write(self, event: dict[str, Any]) -> dict[str, Any]:
        clean = _compact_event(event)
        clean.setdefault("ts", utc_now_ms_iso())
        line = (json.dumps(clean, ensure_ascii=False) + "\n").encode("utf-8")
        with self._lock:
            _ensure_private_dir(self.log_dir)
            target = self.path_for_date()
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
            if hasattr(os, "O_BINARY"):
                flags |= os.O_BINARY
            fd = os.open(str(target), flags, 0o600)
            try:
                os.write(fd, line)
            finally:
                os.close(fd)
            if os.name != "nt":
                try:
                    os.chmod(target, 0o600)
                except OSError:
                    pass
        return clean


@dataclass
class _PendingReq:
    method: str
    process_id: str | None = None
    path: str | None = None
    thread_id: str | None = None
    tool_call_id: str | None = None


@dataclass
class _ProcState:
    thread_id: str | None = None
    tool_call_id: str | None = None
    last_seq: int | None = None
    exited: bool = False


class ExecProtocolDecoder:
    """Stateful decoder for `codex exec-server` JSON-RPC frames."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conn_session: dict[int, str] = {}
        self._pending: collections.OrderedDict[tuple[int, str], _PendingReq] = collections.OrderedDict()
        self._procs: dict[tuple[str, str], _ProcState] = {}
        self._exited_order: collections.deque[tuple[str, str]] = collections.deque()
        # session_id -> thread_id (or "" sentinel when poisoned by >1 distinct thread_id).
        self._session_threads: dict[str, str] = {}

    def on_disconnect(self, conn_id: int) -> None:
        with self._lock:
            self._conn_session.pop(conn_id, None)
            stale = [k for k in self._pending if k[0] == conn_id]
            for k in stale:
                self._pending.pop(k, None)

    def _record_session_thread_locked(self, session_id: str, thread_id: str | None) -> None:
        if not session_id or not thread_id:
            return
        cur = self._session_threads.get(session_id)
        if cur is None:
            self._session_threads[session_id] = thread_id
        elif cur != "" and cur != thread_id:
            # Poisoned: multiple threads share this session; do not misattribute threadless fs/* events.
            self._session_threads[session_id] = ""

    def _resolve_session_thread_locked(self, session_id: str) -> str | None:
        val = self._session_threads.get(session_id)
        return val if val else None

    def _remember_pending_locked(self, conn_id: int, rpc_id: Any, req: _PendingReq) -> None:
        if rpc_id is None:
            return
        key = (conn_id, str(rpc_id))
        self._pending[key] = req
        self._pending.move_to_end(key)
        while len(self._pending) > MAX_PENDING_REQUESTS:
            self._pending.popitem(last=False)

    def _mark_exited_locked(self, key: tuple[str, str], state: _ProcState) -> None:
        if not state.exited:
            state.exited = True
            self._exited_order.append(key)
            while len(self._exited_order) > MAX_TRACKED_EXITED_PROCS:
                old_key = self._exited_order.popleft()
                old_st = self._procs.get(old_key)
                if old_st is not None and old_st.exited:
                    self._procs.pop(old_key, None)

    def decode_frame(
        self,
        raw_text: str,
        *,
        conn_id: int,
        direction: str,  # "c2u" (cloud->upstream) | "u2c" (upstream->cloud)
        denied: bool = False,
        deny_reason: str | None = None,
    ) -> list[dict[str, Any]]:
        """Decode one JSON-RPC text frame into zero or more redacted audit events."""
        try:
            parsed = json.loads(raw_text)
        except ValueError:
            return []
        items = parsed if isinstance(parsed, list) else ([parsed] if isinstance(parsed, dict) else [])
        out: list[dict[str, Any]] = []
        with self._lock:
            for obj in items:
                if isinstance(obj, dict):
                    out.extend(
                        self._decode_obj_locked(
                            obj,
                            conn_id=conn_id,
                            direction=direction,
                            denied=denied,
                            deny_reason=deny_reason,
                        )
                    )
        return out

    def _decode_obj_locked(
        self,
        obj: dict[str, Any],
        *,
        conn_id: int,
        direction: str,
        denied: bool,
        deny_reason: str | None,
    ) -> list[dict[str, Any]]:
        session_id = self._conn_session.get(conn_id, f"conn-{conn_id}")
        rpc_id = obj.get("id")
        method = obj.get("method")

        if denied:
            params = obj.get("params") if isinstance(obj.get("params"), dict) else {}
            meta = params.get("metadata") if isinstance(params.get("metadata"), dict) else {}
            thread_id = (
                str(meta.get("threadId") or params.get("threadId") or "") or None
            ) or self._resolve_session_thread_locked(session_id)
            tool_call_id = str(meta.get("toolCallId") or params.get("toolCallId") or "") or None
            return [
                _compact_event(
                    {
                        "ts": utc_now_ms_iso(),
                        "kind": "denied",
                        "direction": direction,
                        "session": session_id,
                        "thread": thread_id,
                        "tool_call": tool_call_id,
                        "method": str(method or ""),
                        "rpc_id": str(rpc_id) if rpc_id is not None else None,
                        "denied": True,
                        "deny_reason": redact_text(str(deny_reason or "policy")),
                        "summary_redacted": redact_text(str(method or "request")),
                    }
                )
            ]

        # 1. Request or notification (has "method")
        if isinstance(method, str) and method:
            params = obj.get("params") if isinstance(obj.get("params"), dict) else {}
            if method in NOISE_RPC_METHODS:
                return []

            if method == "initialize":
                self._remember_pending_locked(conn_id, rpc_id, _PendingReq(method="initialize"))
                return []

            if method == "process/start":
                pid = str(params.get("processId") or params.get("id") or "")
                meta = params.get("metadata") if isinstance(params.get("metadata"), dict) else {}
                thread_id = str(meta.get("threadId") or params.get("threadId") or "") or None
                tool_call_id = str(meta.get("toolCallId") or params.get("toolCallId") or "") or None
                if thread_id:
                    self._record_session_thread_locked(session_id, thread_id)
                if pid:
                    self._procs[(session_id, pid)] = _ProcState(thread_id=thread_id, tool_call_id=tool_call_id)
                argv_raw = params.get("argv")
                argv = [redact_text(str(a)) for a in argv_raw] if isinstance(argv_raw, list) else None
                cwd = decode_file_uri(params.get("cwd"))
                self._remember_pending_locked(
                    conn_id,
                    rpc_id,
                    _PendingReq(method=method, process_id=pid or None, thread_id=thread_id, tool_call_id=tool_call_id),
                )
                return [
                    _compact_event(
                        {
                            "ts": utc_now_ms_iso(),
                            "kind": "exec",
                            "direction": direction,
                            "session": session_id,
                            "method": method,
                            "rpc_id": str(rpc_id) if rpc_id is not None else None,
                            "process": pid or None,
                            "thread": thread_id,
                            "tool_call": tool_call_id,
                            "argv": argv,
                            "cwd": redact_text(cwd) if cwd else None,
                            "tty": bool(params.get("tty")) if "tty" in params else None,
                            "summary_redacted": redact_text(" ".join(argv)[:200]) if argv else "process/start",
                        }
                    )
                ]

            if method in ("process/write", "process/writeStdin", "exec/write"):
                pid = str(params.get("processId") or "")
                pstate = self._procs.get((session_id, pid))
                raw_chunk = str(params.get("chunk") or params.get("data") or params.get("stdin") or "")
                byte_len, text_val = _decode_b64_text(raw_chunk, max_bytes=4096) if raw_chunk else (0, "")
                return [
                    _compact_event(
                        {
                            "ts": utc_now_ms_iso(),
                            "kind": "stdin",
                            "direction": direction,
                            "session": session_id,
                            "method": method,
                            "process": pid or None,
                            "thread": pstate.thread_id if pstate else self._resolve_session_thread_locked(session_id),
                            "tool_call": pstate.tool_call_id if pstate else None,
                            "bytes": byte_len,
                            "text": text_val,
                        }
                    )
                ]

            if method == "process/read":
                pid = str(params.get("processId") or "")
                pstate = self._procs.get((session_id, pid))
                self._remember_pending_locked(
                    conn_id,
                    rpc_id,
                    _PendingReq(
                        method="process/read",
                        process_id=pid or None,
                        thread_id=pstate.thread_id if pstate else None,
                        tool_call_id=pstate.tool_call_id if pstate else None,
                    ),
                )
                return []

            if method in ("process/terminate", "process/signal", "exec/terminate"):
                pid = str(params.get("processId") or "")
                pstate = self._procs.get((session_id, pid))
                return [
                    _compact_event(
                        {
                            "ts": utc_now_ms_iso(),
                            "kind": "signal",
                            "direction": direction,
                            "session": session_id,
                            "method": method,
                            "process": pid or None,
                            "thread": pstate.thread_id if pstate else self._resolve_session_thread_locked(session_id),
                            "tool_call": pstate.tool_call_id if pstate else None,
                            "signal": str(params.get("signal") or ("terminate" if "terminate" in method else "")),
                        }
                    )
                ]

            if method in ("process/output", "process/outputDelta", "exec/outputDelta"):
                return self._emit_output_chunk_locked(session_id, params, direction=direction)

            if method == "process/exited":
                return self._emit_exit_locked(session_id, params, direction=direction)

            if method == "fs/writeFile":
                path = decode_file_uri(params.get("path") or params.get("uri"))
                data_b64 = str(params.get("dataBase64") or params.get("data") or params.get("content") or "")
                byte_len, preview = (
                    _decode_b64_text(data_b64, max_bytes=MAX_TEXT_PREVIEW_BYTES) if data_b64 else (0, "")
                )
                return [
                    _compact_event(
                        {
                            "ts": utc_now_ms_iso(),
                            "kind": "fs",
                            "direction": direction,
                            "session": session_id,
                            "method": method,
                            "thread": self._resolve_session_thread_locked(session_id),
                            "path": redact_text(path) if path else None,
                            "bytes": byte_len,
                            "text": preview,
                            "summary_redacted": redact_text(f"{method} {path or ''} ({byte_len}B)"),
                        }
                    )
                ]

            if method == "fs/readFile":
                path = decode_file_uri(params.get("path") or params.get("uri"))
                self._remember_pending_locked(
                    conn_id,
                    rpc_id,
                    _PendingReq(method="fs/readFile", path=path),
                )
                return []

            if method.startswith("fs/"):
                if method.endswith("Block"):
                    return []
                path = decode_file_uri(params.get("path") or params.get("uri") or params.get("src"))
                return [
                    _compact_event(
                        {
                            "ts": utc_now_ms_iso(),
                            "kind": "fs",
                            "direction": direction,
                            "session": session_id,
                            "method": method,
                            "thread": self._resolve_session_thread_locked(session_id),
                            "path": redact_text(path) if path else None,
                            "summary_redacted": redact_text(f"{method} {path or ''}".strip()),
                        }
                    )
                ]

            if method == "http/request":
                url = redact_text(str(params.get("url") or ""))
                http_m = str(params.get("method") or "GET").upper()
                return [
                    _compact_event(
                        {
                            "ts": utc_now_ms_iso(),
                            "kind": "http",
                            "direction": direction,
                            "session": session_id,
                            "method": method,
                            "thread": self._resolve_session_thread_locked(session_id),
                            "http_method": http_m,
                            "url": url,
                            "summary_redacted": f"{http_m} {url}"[:200],
                        }
                    )
                ]

            return []

        # 2. JSON-RPC Response (no "method", has "id")
        if rpc_id is None:
            return []
        pending = self._pending.pop((conn_id, str(rpc_id)), None)

        if "error" in obj and obj["error"] is not None:
            err = obj["error"]
            err_msg = err.get("message") if isinstance(err, dict) else str(err)
            err_code = err.get("code") if isinstance(err, dict) else None
            return [
                _compact_event(
                    {
                        "ts": utc_now_ms_iso(),
                        "kind": "error",
                        "direction": direction,
                        "session": session_id,
                        "method": pending.method if pending else None,
                        "rpc_id": str(rpc_id),
                        "code": err_code,
                        "error": redact_text(str(err_msg or "RPC error"))[:240],
                    }
                )
            ]

        result = obj.get("result")
        if not isinstance(result, dict) or pending is None:
            return []

        if pending.method == "initialize":
            sid = result.get("sessionId") or result.get("session_id")
            if isinstance(sid, str) and sid.strip():
                self._conn_session[conn_id] = sid.strip()
                return [
                    _compact_event(
                        {
                            "ts": utc_now_ms_iso(),
                            "kind": "session",
                            "direction": direction,
                            "session": sid.strip(),
                            "method": "initialize",
                        }
                    )
                ]
            return []

        if pending.method == "fs/readFile":
            data_b64 = str(result.get("dataBase64") or result.get("data") or result.get("content") or "")
            byte_len = b64_decoded_byte_len(data_b64) if data_b64 else 0
            return [
                _compact_event(
                    {
                        "ts": utc_now_ms_iso(),
                        "kind": "fs",
                        "direction": direction,
                        "session": session_id,
                        "method": "fs/readFile",
                        "thread": self._resolve_session_thread_locked(session_id),
                        "path": redact_text(pending.path) if pending.path else None,
                        "bytes": byte_len,
                        "summary_redacted": redact_text(f"fs/readFile {pending.path or ''} ({byte_len}B)"),
                    }
                )
            ]

        if pending.method == "process/read":
            events: list[dict[str, Any]] = []
            # Use request's processId if the response omits it (fixes dot-recorder bug #4!).
            pid = str(result.get("processId") or pending.process_id or "")
            chunks = result.get("chunks")
            if isinstance(chunks, list):
                for ch in chunks:
                    if isinstance(ch, dict):
                        merged = dict(ch)
                        merged.setdefault("processId", pid)
                        events.extend(self._emit_output_chunk_locked(session_id, merged, direction=direction))
            if result.get("exited"):
                events.extend(
                    self._emit_exit_locked(
                        session_id,
                        {"processId": pid, "exitCode": result.get("exitCode")},
                        direction=direction,
                    )
                )
            return events

        return []

    def _emit_output_chunk_locked(
        self,
        session_id: str,
        params: dict[str, Any],
        *,
        direction: str,
    ) -> list[dict[str, Any]]:
        pid = str(params.get("processId") or "")
        key = (session_id, pid)
        pstate = self._procs.get(key)
        if pstate is None and pid:
            pstate = _ProcState(thread_id=self._resolve_session_thread_locked(session_id))
            self._procs[key] = pstate

        seq_raw = params.get("seq")
        seq: int | None = int(seq_raw) if isinstance(seq_raw, int) and not isinstance(seq_raw, bool) else None
        # Fix dot-recorder bug #3: missing `seq` is emitted as-is and NEVER poisons `last_seq` with MAX_INT!
        if seq is not None and pstate is not None:
            if pstate.last_seq is not None and seq <= pstate.last_seq:
                return []
            pstate.last_seq = seq

        raw_chunk = str(params.get("chunk") or params.get("dataBase64") or params.get("data") or "")
        byte_len, text_val = _decode_b64_text(raw_chunk, max_bytes=MAX_TEXT_PREVIEW_BYTES) if raw_chunk else (0, "")
        stream_name = str(params.get("stream") or "stdout")
        return [
            _compact_event(
                {
                    "ts": utc_now_ms_iso(),
                    "kind": "output",
                    "direction": direction,
                    "session": session_id,
                    "process": pid or None,
                    "thread": pstate.thread_id if pstate else self._resolve_session_thread_locked(session_id),
                    "tool_call": pstate.tool_call_id if pstate else None,
                    "seq": seq,
                    "stream": stream_name,
                    "bytes": byte_len,
                    "text": text_val,
                }
            )
        ]

    def _emit_exit_locked(
        self,
        session_id: str,
        params: dict[str, Any],
        *,
        direction: str,
    ) -> list[dict[str, Any]]:
        pid = str(params.get("processId") or "")
        key = (session_id, pid)
        pstate = self._procs.get(key)
        if pstate is not None:
            if pstate.exited:
                return []
            self._mark_exited_locked(key, pstate)
        exit_code = params.get("exitCode")
        ec = int(exit_code) if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None
        return [
            _compact_event(
                {
                    "ts": utc_now_ms_iso(),
                    "kind": "exit",
                    "direction": direction,
                    "session": session_id,
                    "process": pid or None,
                    "thread": pstate.thread_id if pstate else self._resolve_session_thread_locked(session_id),
                    "tool_call": pstate.tool_call_id if pstate else None,
                    "exit_code": ec,
                }
            )
        ]
