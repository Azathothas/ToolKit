# SPDX-License-Identifier: 0BSD
"""Plane 3 codex exec-server JSON-RPC protocol decoder, policy guardrails, and daily JSONL recorder.

Writes redacted, structured events to `<log_dir>/exec-events-YYYY-MM-DD.jsonl`
(dir 0700, file 0600 on POSIX). Decoding rules:
- Secret/PII redaction on argv, stdin, output, URLs, and file previews
- A missing `seq` never poisons `last_seq`
- Every request id (known, unknown or noise) keeps its method in the pending table, keyed by
  connection, direction and id, so an error response is always attributed to its method.
  Errors answering noise probes (`fs/getMetadata` not-found and friends) are dropped.
- `fs/copy` and friends record `sourcePath` as `path` and `destinationPath` as `dest`
- Accurate base64 decoded byte counts (handling `=` padding)
- Bounded state eviction for exited processes and pending requests
- Protocol drift: the first sighting of an unknown method emits `rpc_unknown` with its
  parameter KEY names, and `initialize` records the key names of its params and result.
  Values are never recorded by either.

Policy guard (`--read-only-fs`, `--deny-cmd-regex`) is ADVISORY, not a sandbox:
- It only sees exec-server JSON-RPC. `process/start` runs an arbitrary program, so a Dot can
  still write files through a shell (`cmd /c echo x > f`); `--deny-cmd-regex` is a pattern
  match over argv and is trivially evaded by quoting or indirection.
- Read-only mode allows known readers by prefix and denies known writers (`fs/writeFile`,
  `fs/writeBlock`, `fs/remove`, `fs/copy`, `fs/rename`, `fs/createDirectory`, `fs/open` in
  any mode other than `read`, ...). Methods it cannot classify are logged and allowed in
  `advisory` mode and denied in `strict` mode (the default).
- `process/*`, `http/request` and session methods are outside the read-only guard.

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
from .errors import ValidationError, redact_argv, redact_text
from .registry import process as bridge_env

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

# Method names served by `codex exec-server` (read from the dispatch string table of codex
# 26.1209) plus the aliases this decoder accepts. Anything else is protocol drift.
EXEC_SERVER_KNOWN_METHODS: frozenset[str] = frozenset(
    {
        "initialize",
        "initialized",
        "http/request",
        "environment/info",
        "environment/status",
        "environmentConfig/read",
        "capabilityRoots/discoverV1",
        "capabilities/discoverV2",
        "process/start",
        "process/read",
        "process/write",
        "process/signal",
        "process/terminate",
        "process/output",
        "process/exited",
        "process/closed",
        "process/outputDelta",
        "process/writeStdin",
        "exec/write",
        "exec/terminate",
        "exec/outputDelta",
        "fs/readFile",
        "fs/open",
        "fs/readBlock",
        "fs/writeBlock",
        "fs/close",
        "fs/writeFile",
        "fs/createDirectory",
        "fs/watchMissing",
        "fs/getMetadataBatch",
        "fs/getMetadata",
        "fs/canonicalize",
        "fs/readDirectory",
        "fs/walk",
        "fs/remove",
        "fs/copy",
    }
)

# Read-only guard classification. Prefix matching so `fs/readFoo` keeps working when added.
READ_ONLY_FS_READ_PREFIXES: tuple[str, ...] = (
    "fs/read",
    "fs/getMetadata",
    "fs/canonicalize",
    "fs/watch",
    "fs/unwatch",
    "fs/list",
    "fs/stat",
    "fs/walk",
    "fs/close",
)
READ_ONLY_FS_WRITE_PREFIXES: tuple[str, ...] = (
    "fs/write",
    "fs/remove",
    "fs/delete",
    "fs/unlink",
    "fs/copy",
    "fs/rename",
    "fs/move",
    "fs/create",
    "fs/mkdir",
    "fs/chmod",
    "fs/chown",
    "fs/truncate",
    "fs/symlink",
    "fs/link",
    "fs/set",
    "fs/append",
    "fs/replace",
)
# Methods that the read-only guard does not judge: execution, network and session plumbing.
READ_ONLY_OUT_OF_SCOPE_PREFIXES: tuple[str, ...] = ("process/", "exec/", "http/")
READ_ONLY_OUT_OF_SCOPE_METHODS: frozenset[str] = frozenset(
    {
        "initialize",
        "initialized",
        "environment/info",
        "environment/status",
        "environmentConfig/read",
        "capabilityRoots/discoverV1",
        "capabilities/discoverV2",
    }
)
READ_ONLY_MODES: tuple[str, ...] = ("strict", "advisory")
DEFAULT_READ_ONLY_MODE = "strict"

MAX_DRIFT_METHODS = 256
MAX_DRIFT_KEYS = 32
MAX_DRIFT_KEY_CHARS = 64


def default_exec_log_dir(codex_home: Path | None = None) -> Path:
    """Resolve the default directory for Plane 3 exec-recorder daily JSONL logs.

    When `codex_home` is explicitly provided, keeps logs strictly profile-isolated under
    `<codex_home>/.dot_bridge`. Global env overrides apply only when `codex_home` is None.
    """
    if codex_home is not None:
        return codex_home.expanduser().resolve() / STATE_DIR_NAME
    for env_key in ("DOT_BRIDGE_EXEC_LOG_DIR", "DOT_RECORDER_DIR"):
        raw = (bridge_env.get(env_key) or "").strip()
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


def param_key_names(value: Any) -> list[str] | None:
    """Return the sorted top-level KEY names of a JSON object (never its values), bounded."""
    if not isinstance(value, dict):
        return None
    names = sorted(str(k)[:MAX_DRIFT_KEY_CHARS] for k in value)
    return names[:MAX_DRIFT_KEYS]


def classify_read_only_method(method: str, params: dict[str, Any] | None = None) -> str:
    """Classify a method for the read-only guard: `read`, `write`, `out_of_scope` or `unknown`."""
    if method in READ_ONLY_OUT_OF_SCOPE_METHODS or method.startswith(READ_ONLY_OUT_OF_SCOPE_PREFIXES):
        return "out_of_scope"
    if method == "fs/open":
        # FsOpenMode is `read` | `replace`; anything but an explicit `read` may truncate.
        mode = (params or {}).get("mode")
        return "read" if isinstance(mode, str) and mode.lower() == "read" else "write"
    if method.startswith(READ_ONLY_FS_WRITE_PREFIXES):
        return "write"
    if method.startswith(READ_ONLY_FS_READ_PREFIXES):
        return "read"
    return "unknown"


@dataclass(frozen=True)
class PolicyDecision:
    """Outcome of `ExecPolicyGuard.evaluate`: a deny reason, an advisory note, or neither."""

    deny_reason: str | None = None
    advisory: str | None = None


@dataclass
class ExecPolicyGuard:
    """Advisory policy guardrails for Plane 3 exec-server proxy frames (see module docstring)."""

    read_only_fs: bool = False
    deny_cmd_patterns: tuple[re.Pattern[str], ...] = ()
    read_only_mode: str = DEFAULT_READ_ONLY_MODE

    @classmethod
    def from_options(
        cls,
        *,
        read_only_fs: bool = False,
        deny_cmd_regexes: list[str] | tuple[str, ...] = (),
        read_only_mode: str | None = None,
    ) -> ExecPolicyGuard:
        compiled: list[re.Pattern[str]] = []
        for pat in deny_cmd_regexes:
            if not pat or not pat.strip():
                continue
            try:
                compiled.append(re.compile(pat))
            except re.error as exc:
                raise ValidationError(f"Invalid --deny-cmd-regex pattern {pat!r}: {exc}") from exc
        mode = (read_only_mode or DEFAULT_READ_ONLY_MODE).strip().lower()
        if mode not in READ_ONLY_MODES:
            raise ValidationError(
                f"Invalid --read-only-mode {read_only_mode!r}; expected one of {', '.join(READ_ONLY_MODES)}.",
                code="invalid_read_only_mode",
            )
        return cls(read_only_fs=bool(read_only_fs), deny_cmd_patterns=tuple(compiled), read_only_mode=mode)

    @property
    def is_active(self) -> bool:
        return bool(self.read_only_fs or self.deny_cmd_patterns)

    def check_request(self, obj: dict[str, Any]) -> str | None:
        """Return a deny reason string if this JSON-RPC request should be blocked, else None."""
        return self.evaluate(obj).deny_reason

    def evaluate(self, obj: dict[str, Any]) -> PolicyDecision:
        """Judge one parsed JSON-RPC message. Only requests and notifications with a method are judged."""
        method = obj.get("method")
        if not isinstance(method, str) or not method:
            return PolicyDecision()
        params = obj.get("params") if isinstance(obj.get("params"), dict) else {}
        if self.read_only_fs:
            cls = classify_read_only_method(method, params)
            if cls == "write":
                return PolicyDecision(deny_reason=f"read_only_fs: blocked {method}")
            if cls == "unknown":
                if self.read_only_mode == "strict":
                    return PolicyDecision(deny_reason=f"read_only_fs(strict): blocked unclassified {method}")
                return PolicyDecision(advisory=f"read_only_fs(advisory): allowed unclassified {method}")
        return PolicyDecision(deny_reason=self._check_cmd(method, params))

    def _check_cmd(self, method: str, params: dict[str, Any]) -> str | None:
        if self.deny_cmd_patterns and method == "process/start":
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
    noise: bool = False
    param_keys: list[str] | None = None


@dataclass
class _ProcState:
    thread_id: str | None = None
    tool_call_id: str | None = None
    last_seq: int | None = None
    exited: bool = False


_OPPOSITE_DIRECTION = {"c2u": "u2c", "u2c": "c2u"}


def _rpc_id_key(rpc_id: Any) -> str:
    # JSON encoding keeps `1` and `"1"` distinct; both are legal JSON-RPC ids.
    try:
        return json.dumps(rpc_id, sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        return repr(rpc_id)


def _str_param(params: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        val = params.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _fs_paths(params: dict[str, Any]) -> tuple[str | None, str | None]:
    """Return (source path, destination path) for an fs/* request, decoding file:// URIs."""
    src = _str_param(params, "path", "sourcePath", "uri", "src")
    dst = _str_param(params, "destinationPath", "dest", "target")
    return decode_file_uri(src), decode_file_uri(dst)


class ExecProtocolDecoder:
    """Stateful decoder for `codex exec-server` JSON-RPC frames."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conn_session: dict[int, str] = {}
        # (conn_id, direction the request travelled, encoded id) -> request context.
        self._pending: collections.OrderedDict[tuple[int, str, str], _PendingReq] = collections.OrderedDict()
        self._procs: dict[tuple[str, str], _ProcState] = {}
        self._exited_order: collections.deque[tuple[str, str]] = collections.deque()
        # session_id -> thread_id (or "" sentinel when poisoned by >1 distinct thread_id).
        self._session_threads: dict[str, str] = {}
        self._seen_unknown: set[str] = set()

    def on_disconnect(self, conn_id: int) -> None:
        with self._lock:
            self._conn_session.pop(conn_id, None)
            stale = [k for k in self._pending if k[0] == conn_id]
            for k in stale:
                self._pending.pop(k, None)

    def session_for_conn(self, conn_id: int) -> str | None:
        with self._lock:
            return self._conn_session.get(conn_id)

    def live_processes(
        self,
        *,
        thread_id: str | None = None,
        tool_call_id: str | None = None,
        session_id: str | None = None,
        process_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List non-exited processes on live connections matching every given filter."""
        with self._lock:
            conn_by_session: dict[str, int] = {}
            for conn, sess in self._conn_session.items():
                conn_by_session[sess] = conn
            out: list[dict[str, Any]] = []
            for (sess, pid), st in self._procs.items():
                if st.exited or sess not in conn_by_session:
                    continue
                if thread_id is not None and st.thread_id != thread_id:
                    continue
                if tool_call_id is not None and st.tool_call_id != tool_call_id:
                    continue
                if session_id is not None and sess != session_id:
                    continue
                if process_id is not None and pid != process_id:
                    continue
                out.append(
                    {
                        "conn": conn_by_session[sess],
                        "session": sess,
                        "process": pid,
                        "thread": st.thread_id,
                        "tool_call": st.tool_call_id,
                    }
                )
            return out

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

    def _remember_pending_locked(self, conn_id: int, direction: str, rpc_id: Any, req: _PendingReq) -> None:
        if rpc_id is None:
            return
        key = (conn_id, direction, _rpc_id_key(rpc_id))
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
        return self.decode_parsed(parsed, conn_id=conn_id, direction=direction, denied=denied, deny_reason=deny_reason)

    def decode_parsed(
        self,
        parsed: Any,
        *,
        conn_id: int,
        direction: str,
        denied: bool = False,
        deny_reason: str | None = None,
    ) -> list[dict[str, Any]]:
        """Decode an already-parsed JSON-RPC message or batch into redacted audit events."""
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

    def _drift_event_locked(
        self, obj: dict[str, Any], method: str, *, session_id: str, direction: str
    ) -> dict[str, Any] | None:
        if method in EXEC_SERVER_KNOWN_METHODS or method in self._seen_unknown:
            return None
        if len(self._seen_unknown) >= MAX_DRIFT_METHODS:
            return None
        self._seen_unknown.add(method)
        return _compact_event(
            {
                "ts": utc_now_ms_iso(),
                "kind": "rpc_unknown",
                "direction": direction,
                "session": session_id,
                "method": redact_text(method[:128]),
                "has_id": obj.get("id") is not None,
                "param_keys": param_key_names(obj.get("params")),
            }
        )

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
            path, dest = _fs_paths(params) if str(method or "").startswith("fs/") else (None, None)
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
                        "path": redact_text(path) if path else None,
                        "dest": redact_text(dest) if dest else None,
                        "denied": True,
                        "deny_reason": redact_text(str(deny_reason or "policy")),
                        "summary_redacted": redact_text(str(method or "request")),
                    }
                )
            ]

        # 1. Request or notification (has "method").
        if isinstance(method, str) and method:
            params = obj.get("params") if isinstance(obj.get("params"), dict) else {}
            # Every request id is tracked so its error response keeps the method name.
            self._remember_pending_locked(
                conn_id, direction, rpc_id, _PendingReq(method=method, noise=method in NOISE_RPC_METHODS)
            )
            drift = self._drift_event_locked(obj, method, session_id=session_id, direction=direction)
            events = [drift] if drift is not None else []
            if method in NOISE_RPC_METHODS:
                return events
            events.extend(
                self._decode_method_locked(
                    method, params, rpc_id=rpc_id, conn_id=conn_id, session_id=session_id, direction=direction
                )
            )
            return events

        # 2. JSON-RPC response (no "method", has "id"); its request travelled the other way.
        if rpc_id is None:
            return []
        req_direction = _OPPOSITE_DIRECTION.get(direction, direction)
        pending = self._pending.pop((conn_id, req_direction, _rpc_id_key(rpc_id)), None)

        if "error" in obj and obj["error"] is not None:
            if pending is not None and pending.noise:
                return []
            if pending is not None and pending.method == "process/start" and pending.process_id:
                # A rejected start never ran: it must not stay "live" for running counts or kill targeting.
                failed = self._procs.get((session_id, pending.process_id))
                if failed is not None:
                    self._mark_exited_locked((session_id, pending.process_id), failed)
            err = obj["error"]
            err_msg = err.get("message") if isinstance(err, dict) else str(err)
            err_code = err.get("code") if isinstance(err, dict) else None
            thread_id = (pending.thread_id if pending else None) or self._resolve_session_thread_locked(session_id)
            return [
                _compact_event(
                    {
                        "ts": utc_now_ms_iso(),
                        "kind": "error",
                        "direction": direction,
                        "session": session_id,
                        "method": pending.method if pending else None,
                        "untracked": True if pending is None else None,
                        "rpc_id": str(rpc_id),
                        "process": pending.process_id if pending else None,
                        "thread": thread_id,
                        "tool_call": pending.tool_call_id if pending else None,
                        "path": redact_text(pending.path) if pending and pending.path else None,
                        "code": err_code,
                        "error": redact_text(str(err_msg or "RPC error"))[:240],
                    }
                )
            ]

        result = obj.get("result")
        if pending is None:
            return []

        if pending.method == "initialize":
            sid_raw = (result.get("sessionId") or result.get("session_id")) if isinstance(result, dict) else None
            sid = sid_raw.strip() if isinstance(sid_raw, str) and sid_raw.strip() else None
            if sid:
                self._conn_session[conn_id] = sid
            return [
                _compact_event(
                    {
                        "ts": utc_now_ms_iso(),
                        "kind": "session" if sid else "handshake",
                        "direction": direction,
                        "session": sid or session_id,
                        "method": "initialize",
                        "param_keys": pending.param_keys,
                        "result_keys": param_key_names(result),
                    }
                )
            ]

        if not isinstance(result, dict):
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
            # Fall back to the request's processId when the response omits it.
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

    def _decode_method_locked(
        self,
        method: str,
        params: dict[str, Any],
        *,
        rpc_id: Any,
        conn_id: int,
        session_id: str,
        direction: str,
    ) -> list[dict[str, Any]]:
        if method == "initialize":
            self._remember_pending_locked(
                conn_id, direction, rpc_id, _PendingReq(method="initialize", param_keys=param_key_names(params))
            )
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
            argv = redact_argv(argv_raw) if isinstance(argv_raw, list) else None
            cwd = decode_file_uri(params.get("cwd"))
            self._remember_pending_locked(
                conn_id,
                direction,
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
            self._remember_pending_locked(
                conn_id,
                direction,
                rpc_id,
                _PendingReq(
                    method=method,
                    process_id=pid or None,
                    thread_id=pstate.thread_id if pstate else None,
                    tool_call_id=pstate.tool_call_id if pstate else None,
                ),
            )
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
                direction,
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
            self._remember_pending_locked(
                conn_id,
                direction,
                rpc_id,
                _PendingReq(
                    method=method,
                    process_id=pid or None,
                    thread_id=pstate.thread_id if pstate else None,
                    tool_call_id=pstate.tool_call_id if pstate else None,
                ),
            )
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
            path, _dest = _fs_paths(params)
            self._remember_pending_locked(conn_id, direction, rpc_id, _PendingReq(method=method, path=path))
            data_b64 = str(params.get("dataBase64") or params.get("data") or params.get("content") or "")
            byte_len, preview = _decode_b64_text(data_b64, max_bytes=MAX_TEXT_PREVIEW_BYTES) if data_b64 else (0, "")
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
            path, _dest = _fs_paths(params)
            self._remember_pending_locked(conn_id, direction, rpc_id, _PendingReq(method="fs/readFile", path=path))
            return []

        if method.startswith("fs/"):
            path, dest = _fs_paths(params)
            self._remember_pending_locked(conn_id, direction, rpc_id, _PendingReq(method=method, path=path))
            # The handle family (`*Block`, `fs/close`) carries handles and data, not paths; errors stay attributed.
            if method.endswith("Block") or method == "fs/close":
                return []
            mode = params.get("mode")
            arrow = f" -> {dest}" if dest else ""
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
                        "dest": redact_text(dest) if dest else None,
                        "mode": mode if isinstance(mode, str) else None,
                        "summary_redacted": redact_text(f"{method} {path or ''}{arrow}".strip()),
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
