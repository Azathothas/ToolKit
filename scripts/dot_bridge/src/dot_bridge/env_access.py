# SPDX-License-Identifier: 0BSD
"""Direct, agent-free access to a cloud environment through EnvironmentService.

Targets:

* `worker`: the managed container of a live bound worker (a worker_spawn name, a worker key, or a
  `dot-worker list` key-hash prefix). The container is shared with that worker's own turns.
* `dot_workspace`: the Dot's own cloud workspace. Explicit opt-in (`--target dot-workspace`).
* `pc`: the operator's connected PC, status and info only. Exec, read and write there would run
  through the desktop exec-server relay, outside the desktop app's own guard and outside the Plane 3
  recorder (`dot_bridge exec ...`), so they are refused.

Every exec, read, write, listing, push and pull is appended to a local zero-PII audit log
(`$CODEX_HOME/.dot_bridge/env/audit.jsonl`): verb, target kind, a short hash of the target, a hash of
the argv or path, exit code, byte count and duration. Commands, paths and output are never stored.
"""

from __future__ import annotations

import base64
import datetime as dt
import functools
import hashlib
import json
import math
import os
import posixpath
import re
import secrets
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext, suppress
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from filelock import Timeout

from .profile_locks import FileLock
from .profile_paths import creation_mode, make_directory
from .cloud_env import PHASE_STOPPED, EnvService, computer_environment, managed_cwd
from .compute_record import (
    HandedOver,
    LeaseFileLock,
    LeaseRow,
    WorkLock,
    clock_text,
    align_running_allocation,
    for_released_timers,
    holder,
    quiet_deadline,
    reconcile,
    recorded_settings,
    unasked,
)
from .compute_repeat import momentary, steady
from .container_lock import ContainerLock, compute_root, draft_mutex, workspace_root
from .errors import AsbRpcError, AuthError, BridgeError, CloudEnvBusyError, ValidationError
from .fileio import _ensure_private_dir, atomic_replace, atomic_write_text, in_use, read_shared, read_shared_bytes
from .upstream import current_deadline, request_deadline

AUDIT_SCHEMA_VERSION = 1
TARGET_KINDS: tuple[str, ...] = ("worker", "dot_workspace", "pc")
CLI_TARGETS: dict[str, str] = {"dot-workspace": "dot_workspace", "pc": "pc"}
VERBS: tuple[str, ...] = ("status", "info", "exec", "read", "write", "ls", "push", "pull")
PC_VERBS = frozenset({"status", "info"})
DEFAULT_OUTPUT_CAP = 64 * 1024
MAX_OUTPUT_CAP = 8 * 1024 * 1024
DEFAULT_TIMEOUT_MS = 60_000
MAX_TIMEOUT_MS = 600_000
# Bytes per WriteFile/ReadFile call in push and pull; larger files travel as numbered parts.
# Measured 2026-12-14 on a managed container: one call of 32 MiB succeeds both ways (write 14 s, read
# 4 s); 48 MiB is refused ("Failed to buffer the request body: length limit exceeded", the base64 JSON
# body). 4 MiB parts keep each call near one second and well under that limit.
CHUNK_BYTES = 4 * 1024 * 1024
MEASURED_MAX_SINGLE_IO_BYTES = 32 * 1024 * 1024
MAX_HISTORY_BYTES = 1024 * 1024
PARTIAL_SUFFIX = ".dot_bridge-partial"
# Exit codes of the upload finalize script (distinct from any coreutils status).
EXIT_SHA_MISMATCH = 86
EXIT_TARGET_IS_DIR = 87
_SHA_RE = re.compile(r"\\?([0-9a-fA-F]{64})(?![0-9a-fA-F])")
_PULL_DIR_RE = re.compile(r"/tmp/dot_bridge-(?:pull|read)\.[A-Za-z0-9]{10}")

# Remote scripts. Parameters travel as argv, never interpolated.
#
# Upload: the bytes land in a private directory (`mktemp -d`, beside the target so the rename stays on one
# filesystem), are verified there, and are renamed onto the target with `mv -T`, which refuses to move the
# file into a directory. An existing target keeps its mode; a new one takes the pushed file's mode.
PUT_STAGE_SCRIPT = 'mkdir -p -- "$1" && mktemp -d -- "$2"'
PUT_FINALIZE_SCRIPT = r"""set -eu
d=$1; t=$2; want=$3; n=$4; mode=$5
f="$d/data"
if [ "$n" -gt 1 ]; then LC_ALL=C; export LC_ALL; cat -- "$d"/p.* > "$f"; fi
got=$(sha256sum < "$f"); got=${got%% *}
[ "$got" = "$want" ] || { echo DOT_BRIDGE_SHA_MISMATCH; exit 86; }
if [ -d "$t" ]; then echo DOT_BRIDGE_TARGET_IS_DIR; exit 87; fi
if [ -e "$t" ]; then chmod --reference="$t" -- "$f" 2>/dev/null || true
elif [ -n "$mode" ]; then chmod -- "$mode" "$f"; fi
mv -T -f -- "$f" "$t"
rm -rf -- "$d" || true
"""
# Size (through a symlink) and hash of a regular file. Hashing stdin keeps the file name out of the
# output, so a backslash or newline in it cannot change the line format.
STAT_SCRIPT = r"""set -e
f=$1
[ -f "$f" ] || { echo DOT_BRIDGE_NOT_A_FILE >&2; exit 2; }
stat -L -c %s -- "$f"
sha256sum < "$f"
"""
# A failed shell command and a non-regular entry are both inconclusive. Only this probe declares absence.
UPLOAD_PROBE_SCRIPT = (
    r"""f=$1
[ ! -L "$f" ] || exit 1
if [ ! -e "$f" ]; then
    parent=${f%/*}
    [ -d "${parent:-/}" ] && [ -x "${parent:-/}" ] || exit 1
    echo DOT_BRIDGE_MISSING
    exit 44
fi
"""
    + STAT_SCRIPT
)
# Parts of a large file in a private directory under /tmp (a fixed template, so the name is checkable).
SPLIT_SCRIPT = r"""set -e
d=$(mktemp -d /tmp/dot_bridge-pull.XXXXXXXXXX)
split -b "$1" -a 6 -d -- "$2" "$d/p." || { rm -rf -- "$d"; exit 1; }
echo "$d"
"""
# `read`: the size, and for a file over the cap a copy of its first `cap` bytes, so no more than the cap
# is ever downloaded (ReadFile has no length or offset).
READ_PROBE_SCRIPT = r"""set -e
f=$1; cap=$2
s=$(stat -L -c %s -- "$f")
echo "$s"
if [ "$s" -gt "$cap" ]; then
    d=$(mktemp -d /tmp/dot_bridge-read.XXXXXXXXXX)
    head -c "$cap" -- "$f" > "$d/head" || { rm -rf -- "$d"; exit 1; }
    echo "$d"
fi
"""

PC_REFUSAL = (
    "The PC target offers status and info only. Exec, read and write on this PC through the cloud relay "
    "would bypass the desktop app's guard and the Plane 3 recorder; run local commands locally."
)


@dataclass(frozen=True)
class Target:
    kind: str
    env_id: str
    worker: str | None = None
    started: float | None = None
    mode: str | None = None
    service: EnvService | None = field(default=None, repr=False, compare=False)
    # The name of the configuration whose draft slot the lease holds.
    configuration: str | None = None
    writer: Callable | None = field(default=None, repr=False, compare=False)

    @property
    def label(self) -> str:
        return _sha(self.env_id, 12)

    def describe(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": self.kind, "environment": self.label}
        if self.worker:
            out["worker"] = self.worker
        if self.configuration:
            out["configuration"] = self.configuration
        return out


def _now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z")


def _sha(value: str | bytes, n: int = 16) -> str:
    data = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(data).hexdigest()[:n]


def remote_path(path: Any) -> str:
    """An absolute POSIX path with no control characters and no `..`; refused otherwise (never guessed).
    `..` is refused rather than normalized: through a symlinked parent the environment resolves it to a
    different file than the lexical result names."""
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValidationError("Remote paths must be absolute POSIX paths (for example /workspace/x.py).")
    if any(ord(c) < 32 for c in path):
        raise ValidationError("Remote paths must not contain control characters.")
    if ".." in path.split("/"):
        raise ValidationError("Remote paths must not contain `..`; name the file directly.")
    return posixpath.normpath(path)


def clamp_cap(value: Any) -> int:
    if value is None:
        return DEFAULT_OUTPUT_CAP
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_OUTPUT_CAP:
        raise ValidationError(f"output_bytes_cap must be an integer between 1 and {MAX_OUTPUT_CAP}.")
    return value


def clamp_timeout_ms(value: Any) -> int:
    if value is None:
        return DEFAULT_TIMEOUT_MS
    if isinstance(value, bool) or not isinstance(value, int) or not 1000 <= value <= MAX_TIMEOUT_MS:
        raise ValidationError(f"timeout_ms must be an integer between 1000 and {MAX_TIMEOUT_MS}.")
    return value


def _utf8_prefix(body: bytes, truncated: bool) -> str | None:
    """The text of `body`, or None when it is not UTF-8. A cut that split the last character drops
    that partial character instead of turning the whole result into base64."""
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError as exc:
        if truncated and exc.start >= len(body) - 3 and exc.reason == "unexpected end of data":
            try:
                return body[: exc.start].decode("utf-8")
            except UnicodeDecodeError:
                return None
        return None


def _sha_of(text: str) -> str | None:
    m = _SHA_RE.match(text.strip())
    return m.group(1).lower() if m else None


def upload_file(service, env, path, data, write, timeout=300, *, private=True):
    """Repeat only the transfer. A lost acknowledgement may hide a complete file."""
    from .upload_slots import upload
    from .upstream import current_deadline, request_deadline

    attempted = False
    end = time.monotonic() + timeout
    if (outer := current_deadline()) is not None:
        end = min(end, outer)

    def remaining():
        left = end - time.monotonic()
        if left <= 0:
            raise BridgeError("Upload timed out before verification. Retry the upload.", code="timeout_error")
        return left

    def send():
        nonlocal attempted
        if attempted:
            result = service.execute(
                env,
                ["bash", "-c", UPLOAD_PROBE_SCRIPT, "_", path],
                timeout_ms=max(1, int(remaining() * 1000)),
                rpc_timeout=remaining(),
            )
            lines = result["stdout"].splitlines()
            if result["exit_code"] == 0 and len(lines) == 2 and (digest := _sha_of(lines[1])):
                if digest == hashlib.sha256(data).hexdigest():
                    return
                if not private:
                    raise BridgeError(
                        "The interrupted upload found different contents. Check the destination before retrying.",
                        code="input_upload_failed",
                    )
            elif (result["exit_code"], lines) != (44, ["DOT_BRIDGE_MISSING"]):
                raise BridgeError(
                    "Could not verify the interrupted upload. Check the destination before retrying.",
                    code="env_bad_response",
                )
        attempted = True
        write(env, path, data, timeout=remaining())

    with request_deadline(end):
        upload(send)


def _clip(text: str, cap: int) -> tuple[str, bool]:
    data = text.encode("utf-8")
    if len(data) < cap:
        return text, False
    # At the cap the server may already have cut the stream, so the flag is set at equality too.
    return data[:cap].decode("utf-8", errors="ignore"), True


# --- worker resolution ---


def _agent_row(home: Path, name: str) -> dict[str, Any] | None:
    path = home / ".dot_bridge" / "agents" / (hashlib.sha256(name.encode()).hexdigest() + ".json")
    try:
        row = json.loads(read_shared(path))
    except (OSError, ValueError):
        return None
    return row if isinstance(row, dict) and row.get("name") == name else None


def resolve_worker_row(home: Path, token: str) -> tuple[str, dict[str, Any]]:
    """(key hash, registry row) for a worker_spawn name, a worker key, or a key-hash prefix (8+ hex)."""
    if not isinstance(token, str) or not token.strip():
        raise ValidationError("A worker name or key is required.")
    from .worker_plane import WorkerRegistry, key_hash

    token = token.strip()
    registry = WorkerRegistry(home / ".dot_bridge" / "workers")
    with registry.lock:
        rows = registry.load()
    candidates = [key_hash(token)]
    agent = _agent_row(home, token)
    if agent and agent.get("helpers"):
        candidates.insert(0, key_hash(f"agent:{agent['id']}:{agent['helpers'][0]}"))
    for khash in candidates:
        if khash in rows:
            return khash, rows[khash]
    if len(token) >= 8 and all(c in "0123456789abcdef" for c in token):
        matches = [h for h in rows if h.startswith(token)]
        if len(matches) == 1:
            return matches[0], rows[matches[0]]
        if len(matches) > 1:
            raise ValidationError(
                "Ambiguous worker key prefix. Use a longer prefix from dot_bridge dot-worker list --show-ids."
            )
    raise BridgeError("Unknown worker. Check `dot_bridge dot-worker list` or worker_list.", code="unknown_id")


ATTACHMENT_TTL_S = 20


class _Attachment:
    """Reuse only a recent inventory verdict. Always read the fork's live attachment set."""

    def __init__(self, home):
        self.path = home / ".dot_bridge" / "env" / "attachment.json"
        self.lock = FileLock(str(self.path) + ".lock", timeout=0)
        self.check = None
        self.proof = {}
        self.started = time.time()
        self.refresh = None
        self.metadata_changed = False

    def bind(self, binding, check, *, created=False):
        self.check = check
        self.binding = _sha(json.dumps(binding, sort_keys=True), 64)
        if created:
            if self.proof and self.started <= time.time() < self.started + ATTACHMENT_TTL_S:
                self.publish()
            return
        try:
            if self.path.is_symlink() or self.path.stat().st_size > 1024:
                return
            saved = json.loads(read_shared_bytes(self.path))
            if (
                isinstance(saved, dict)
                and saved.get("binding") == self.binding
                and 0 <= self.started - saved["at"] < ATTACHMENT_TTL_S
                and all(
                    isinstance(saved.get(key), str) and re.fullmatch("[a-f0-9]{64}", saved[key])
                    for key in ("candidates", "selected")
                )
            ):
                self.proof = saved
                self.started = saved["at"]
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def discard(self):
        previous, self.proof = self.proof, {}
        if self.check and previous:
            try:
                with self.lock:
                    if (
                        not self.path.is_symlink()
                        and self.path.stat().st_size <= 1024
                        and json.loads(read_shared_bytes(self.path)) == dict(previous, binding=self.binding)
                    ):
                        self.path.unlink(missing_ok=True)
            except (OSError, Timeout, ValueError):
                pass

    def validate(self):
        if not self.check:
            return
        try:
            valid = self.check()
        except Exception:
            self.discard()
            raise
        if not valid:
            self.discard()
            raise BridgeError(
                "Lease changed during attachment. Repeat dot_bridge env status with the original --worker value.",
                code="environment_unverified",
            )

    def ensure(self):
        self.validate()
        if self.refresh and (
            self.metadata_changed or not self.proof or not 0 <= time.time() - self.started < ATTACHMENT_TTL_S
        ):
            self.refresh()

    def remember(self, candidates, env):
        self.validate()
        self.proof = dict(
            at=self.started,
            selected=_sha(env, 64),
            candidates=_sha(json.dumps(sorted(candidates)), 64),
        )
        if self.check:
            self.publish()

    def publish(self):
        from .sessions import _atomic_write_json

        try:
            _ensure_private_dir(self.path.parent)
            with self.lock:
                _atomic_write_json(self.path, dict(self.proof, binding=self.binding))
        except (OSError, Timeout):
            pass

    def match(self, candidates):
        if self.proof.get("candidates") == _sha(json.dumps(sorted(candidates)), 64):
            for candidate in candidates:
                if _sha(candidate, 64) == self.proof.get("selected"):
                    if (timings := _timings.get()) is not None:
                        timings.update(attachment_reused=True, inventory_ms=0)
                    return candidate
        self.discard()
        raise BridgeError(
            "Managed attachment changed. Repeat dot_bridge env status with the original --worker value.",
            code="environment_unverified",
        )


def _worker_binding(key, row):
    """Turn counts, active/idle transitions and usage reports can change without a handoff."""
    fields = (
        "owner",
        "owner_pid",
        "generation",
        "thread_id",
        "compute_owner",
        "compute_account",
        "created_at",
        "environment",
        "stop_environment_id",
        "environment_id",
    )
    return key, {field: row[field] for field in fields if field in row}


def allow(target: str | None, verb: str) -> None:
    """Before a sign-in is asked for: no sign-in makes this work."""
    if target == "pc" and verb not in PC_VERBS:
        raise ValidationError(PC_REFUSAL, code="environment_unsupported")


def resolve_target(
    home: Path,
    backend: Any,
    asb: Any,
    *,
    worker: str | None = None,
    target: str | None = None,
    owner=None,
    attachment=None,
) -> Target:
    if bool(worker) == bool(target):
        raise ValidationError("Name exactly one of --worker or --target (dot-workspace or pc).")
    if target:
        kind = CLI_TARGETS.get(target, target)
        if kind not in ("dot_workspace", "pc"):
            raise ValidationError("--target must be dot-workspace or pc (use --worker for a worker container).")
        return Target(kind, computer_environment(backend, "openai_cloud" if kind == "dot_workspace" else "user"))
    if isinstance(worker, str) and _HANDLE.fullmatch(worker):
        return Environments(home, backend, asb).target(worker, owner=owner, attachment=attachment)
    khash, row = resolve_worker_row(home, str(worker))
    env = row.get("environment") if isinstance(row.get("environment"), dict) else {}
    if env.get("mode") != "managed":
        raise ValidationError(
            "Choose a worker started with environment=managed, or use a standalone handle from dot_bridge env start."
        )
    from .worker_plane import ACTIVE_STATES

    if row.get("status") not in ACTIVE_STATES or not isinstance(row.get("thread_id"), str):
        raise BridgeError(
            "The managed container is unavailable. Check dot_bridge dot-worker list in the same profile, or worker_list in the owning MCP session.",
            code="cloud_env_expired",
        )
    if attachment:
        binding = _worker_binding(khash, row)

        def still_bound():
            key, current = resolve_worker_row(home, str(worker))
            attachment.metadata_changed = current != row
            return current.get("status") in ACTIVE_STATES and _worker_binding(key, current) == binding

        attachment.bind(binding, still_bound)
    env_id = managed_environment_id(asb, backend, row["thread_id"], attachment=attachment)
    if env_id is None:
        raise BridgeError(
            "The worker's container is not provisioned yet: it starts on the worker's first turn.",
            code="environment_not_ready",
        )
    if row.get("stop_environment_id", env_id) != env_id:
        raise BridgeError(
            "Managed attachment changed. Recheck env status with the original --worker before retrying.",
            code="environment_unverified",
        )
    return Target("worker", env_id, worker=khash[:12], mode="managed")


def _environment_id(row: Any) -> str:
    if isinstance(row, dict):
        ids = [row[k] for k in ("environmentId", "environment_id") if k in row]
        if ids and all(isinstance(v, str) and v and v.strip() == v == ids[0] for v in ids):
            return ids[0]
    kind = row.get("kind") if isinstance(row, dict) else None
    label = kind if kind in ("openai_cloud", "user") else "unknown"
    raise BridgeError(
        f"The {label} row has a missing, invalid or conflicting environment_id. "
        "Inspect dot_bridge dot computers for a computer row or dot_bridge dot-worker list for a worker attachment.",
        code="environment_unverified",
    )


def managed_environment_id(asb: Any, backend: Any, thread_id: str, *, attachment=None) -> str | None:
    """Select a unique thread attachment after excluding a complete account computer inventory."""
    # Use independent clients and propagate the caller's deadline to the inventory request.
    with ThreadPoolExecutor(max_workers=1) as pool:
        inventory = (
            None if attachment and attachment.proof else pool.submit(copy_context().run, _timed_inventory, backend)
        )
        res = asb.read_thread(thread_id)
    thread = res.get("thread") if isinstance(res, dict) else None
    if not isinstance(thread, dict) or thread.get("id", thread_id) != thread_id:
        raise BridgeError(
            "Cannot verify worker thread. Check the worker with dot_bridge dot-worker list in the owning profile.",
            code="environment_unverified",
        )
    envs = thread.get("environments", [])
    values = envs.get("values") if isinstance(envs, dict) else envs
    if not isinstance(values, list) or any(
        page.get(k)
        for page in (res, thread, envs)
        if isinstance(page, dict)
        for k in ("has_more", "hasMore", "next_cursor", "nextCursor", "next", "error")
    ):
        raise BridgeError(
            "Incomplete or unreadable worker attachments. Check the worker with dot_bridge dot-worker list and retry.",
            code="environment_unverified",
        )
    candidates = {_environment_id(env) for env in values}
    if not candidates:
        return None
    if len(candidates) != len(values):
        raise BridgeError(
            "Ambiguous managed attachments. Check the worker and its thread with dot_bridge dot-worker list.",
            code="environment_unverified",
        )
    previous = None
    if inventory is None:
        previous = attachment.proof["selected"]
        try:
            return attachment.match(candidates)
        except BridgeError:
            # A new PC can change the set without changing the managed target.
            # Rebuild the proof once, before a caller can issue a command.
            attachment.validate()
            attachment.started = time.time()
            remaining = _other_environments(backend, candidates)
    else:
        remaining = candidates - inventory.result()
    if len(remaining) == 1:
        selected = remaining.pop()
        if previous and _sha(selected, 64) != previous:
            raise BridgeError(
                "Managed attachment changed. Recheck env status with the original --worker before retrying.",
                code="environment_unverified",
            )
        if attachment:
            attachment.remember(candidates, selected)
        return selected
    if remaining:
        raise BridgeError(
            "Ambiguous managed attachments. Check the worker and its thread with dot_bridge dot-worker list.",
            code="environment_unverified",
        )
    raise BridgeError(
        "The thread is attached only to an account computer. Choose a worker started with environment=managed.",
        code="environment_unsupported",
    )


# --- audit log ---


class AuditLog:
    """Versioned JSONL rows, appended under a file lock. Holds hashes and numbers only."""

    def __init__(self, home: Path) -> None:
        self.root = home / ".dot_bridge" / "env"
        self.path = self.root / "audit.jsonl"

    def record(self, row: dict[str, Any]) -> None:
        _ensure_private_dir(self.root)
        entry = {"v": AUDIT_SCHEMA_VERSION, "ts": _now_iso(), **row}
        line = (json.dumps(entry, sort_keys=True) + "\n").encode("utf-8")
        with FileLock(str(self.root / "audit.lock"), timeout=15):
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
            fd = os.open(str(self.path), flags, 0o600)
            try:
                os.write(fd, line)
            finally:
                os.close(fd)

    def tail(self, limit: int = 50) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        with self.path.open("rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, size - MAX_HISTORY_BYTES))
            data = fh.read()
        lines = data.decode("utf-8", errors="replace").splitlines()
        if size > MAX_HISTORY_BYTES and lines:
            lines = lines[1:]
        out = []
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("v") == AUDIT_SCHEMA_VERSION:
                out.append(row)
        return out[-max(1, limit) :]


# --- verbs ---


class EnvAccess:
    """One target's direct verbs. Every remote call goes through EnvService; every verb is audited."""

    def __init__(
        self,
        home: Path,
        asb: Any,
        target: Target,
        *,
        chunk_bytes: int = CHUNK_BYTES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not 1024 <= int(chunk_bytes) <= MEASURED_MAX_SINGLE_IO_BYTES:
            raise ValidationError("chunk_bytes must be between 1 KiB and 32 MiB (the measured single-call limit).")
        self.home = home
        self.service = target.service or EnvService(asb)
        self.target = target
        self.chunk_bytes = int(chunk_bytes)
        self.timings = {}
        self.attachment = _Attachment(home)
        self.audit = AuditLog(home)
        self.clock = clock

    def _allow(self, verb: str) -> None:
        allow(self.target.kind, verb)

    def _audited(self, verb: str, fn: Callable[[], dict[str, Any]], **fields: Any) -> dict[str, Any]:
        t0 = self.clock()
        row: dict[str, Any] = {"verb": verb, "target_kind": self.target.kind, "target": self.target.label, **fields}
        if self.target.worker:
            row["worker_hash"] = _sha(self.target.worker)
        try:
            self.attachment.ensure()
            rpc_start = self.clock()
            guard = nullcontext()
            if self.target.writer and verb in ("exec", "write", "push"):
                guard = self.target.writer("command" if verb == "exec" else "upload")
            with guard:
                out = fn()
        except BaseException as exc:
            self.attachment.discard()
            # Every failure is recorded, remote operations may already have happened. The error code is
            # the typed code or the exception class name, never its message.
            if isinstance(exc, BridgeError):
                code = exc.code
            else:
                code = type(exc).__name__ if isinstance(exc, Exception) else "interrupted"
            row.update(ok=False, error_code=code, duration_ms=int((self.clock() - t0) * 1000))
            if verb == "exec":
                row["rpc_ok"] = False
            try:
                self.audit.record(row)
            except Exception:  # noqa: BLE001 - the original error is the one the caller must see
                pass
            raise
        finished = self.clock()
        row.update(ok=True, duration_ms=int((finished - t0) * 1000))
        if verb == "exec":
            code = out["exit_code"]
            row.update(rpc_ok=True, ok=code == 0)
            if code != 0:
                out["status"] = "unknown" if code is None else "failed"
                row["error_code"] = "exit_code_missing" if code is None else "env_command_failed"
        if any(out.get(k) for k in ("truncated", "stdout_truncated", "stderr_truncated")):
            out.setdefault("status", "partial")
            row["truncated"] = True
        for key in ("exit_code", "bytes", "parts"):
            if key in out:
                row[key] = out[key]
        self.audit.record(row)
        out["duration_ms"] = row["duration_ms"]
        if self.timings:
            out.update(self.timings)
            out.setdefault("rpc_ms", int((finished - rpc_start) * 1000))
        return out

    def _default_cwd(self) -> str | None:
        return managed_cwd() if self.target.kind == "worker" else None

    # read-only verbs

    def status(self) -> dict[str, Any]:
        self.attachment.ensure()
        start = self.clock()
        try:
            out = {"target": self.target.describe(), **self.service.status(self.target.env_id)}
        except Exception:
            self.attachment.discard()
            raise
        if self.timings:
            out.update(self.timings, rpc_ms=round((self.clock() - start) * 1000))
        if self.attachment.proof:
            out["attachment_age_s"] = max(0, int(time.time() - self.attachment.started))
            out["attachment_ttl_s"] = ATTACHMENT_TTL_S
        self._record_probe("status")
        if self.target.mode:
            activity = {
                event["verb"]: event["ts"]
                for event in self.audit.tail(4096)
                if event.get("target") == self.target.label
                and event.get("ok")
                and event.get("verb")
                and event.get("ts")
            }
            out["lifecycle"] = lifecycle(
                self.target.started, out.get("phase") or out["status"], self.target.mode, activity
            )
        return out

    def info(self, *, docker=False, docker_context=None) -> dict[str, Any]:
        self.attachment.ensure()
        start = self.clock()
        try:
            result = {"target": self.target.describe(), **self.service.info(self.target.env_id)}
        except Exception:
            self.attachment.discard()
            raise
        if docker or docker_context:
            result["docker"] = self._docker_info(docker_context)
        if self.timings:
            result.update(self.timings, rpc_ms=round((self.clock() - start) * 1000))
        self._record_probe("info")
        return result

    def _docker_info(self, context=None):
        self._allow("exec")
        if context not in (None, "dot-bridge"):
            raise ValidationError("Select the dot-bridge Docker context.")
        script = """df -Pk /workspace | awk 'END {print "free", $4}'
docker "$@" info --format 'driver {{.Driver}}' && docker "$@" system df --format '{{.Type}} {{.Size}}'
"""
        data = {}
        try:
            options = ["--context", context] if context else []
            result = self.exec(["sh", "-c", script, "_", *options], timeout_ms=10000, output_bytes_cap=4096)
        except (OSError, BridgeError):
            return {"status": "unavailable"}
        for line in result["stdout"].splitlines():
            key, _, value = line.rpartition(" ")
            if key == "free" and re.fullmatch("[0-9]{1,20}", value):
                data["workspace_free_bytes"] = int(value) * 1024
            elif key == "driver" and re.fullmatch("[a-zA-Z0-9_.-]{1,48}", value):
                data["driver"] = value
            elif key in ("Images", "Containers", "Local Volumes", "Build Cache") and re.fullmatch(
                r"[0-9.]+[kKMGTPE]?i?B", value
            ):
                data.setdefault("disk_usage", {})[key] = value
        if "driver" not in data:
            data["status"] = "unavailable"
        elif "disk_usage" not in data or "workspace_free_bytes" not in data or result["exit_code"] != 0:
            data["status"] = "partial"
        return data

    def _record_probe(self, verb):
        if self.target.worker:
            self.audit.record(
                dict(
                    verb=verb,
                    target_kind=self.target.kind,
                    target=self.target.label,
                    worker_hash=_sha(self.target.worker),
                    ok=True,
                )
            )

    def exec(
        self,
        argv: list[str],
        *,
        cwd: str | None = None,
        timeout_ms: int | None = None,
        output_bytes_cap: int | None = None,
    ) -> dict[str, Any]:
        self._allow("exec")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            raise ValidationError("argv must be a non-empty list of strings.")
        cap = clamp_cap(output_bytes_cap)
        timeout = clamp_timeout_ms(timeout_ms)
        workdir = remote_path(cwd) if cwd else self._default_cwd()

        def run() -> dict[str, Any]:
            res = self.service.execute(self.target.env_id, argv, cwd=workdir, timeout_ms=timeout, output_bytes_cap=cap)
            stdout, out_cut = _clip(res["stdout"], cap)
            stderr, err_cut = _clip(res["stderr"], cap)
            return {
                "target": self.target.describe(),
                "exit_code": res["exit_code"],
                **({"exit_code_status": res["exit_code_status"]} if res.get("exit_code_status") else {}),
                "stdout": stdout,
                "stderr": stderr,
                "stdout_truncated": out_cut,
                "stderr_truncated": err_cut,
            }

        return self._audited("exec", run, argv_sha256=_sha(json.dumps(argv)), argc=len(argv))

    def _check(self, argv: list[str], what: str) -> str:
        res = self.service.execute(self.target.env_id, argv, timeout_ms=120_000, output_bytes_cap=DEFAULT_OUTPUT_CAP)
        if res["exit_code"] != 0:
            hint = {
                "stat": "Check that the remote source is a readable regular file.",
                "stage upload": "Check permissions and free space in the destination's parent directory.",
                "split": "Check that the source is readable and /tmp has room for its parts.",
            }.get(what, "Check env status for the same target before retrying.")
            if res["exit_code"] is None:
                raise BridgeError(f"{what}: the environment reported no exit code. {hint}", code="exit_code_missing")
            raise BridgeError(
                f"{what} failed in the environment (exit {res['exit_code']}). {hint}", code="env_command_failed"
            )
        return res["stdout"]

    def read(self, path: str, *, output_bytes_cap: int | None = None) -> dict[str, Any]:
        """One ReadFile. Text when the bytes are UTF-8, else base64; at most `output_bytes_cap` bytes."""
        self._allow("read")
        target = remote_path(path)
        cap = clamp_cap(output_bytes_cap)

        def run() -> dict[str, Any]:
            env = self.target.env_id
            probe = self._check(["bash", "-c", READ_PROBE_SCRIPT, "_", target, str(cap)], "stat").split()
            if not probe or not probe[0].isdigit():
                raise BridgeError(
                    "Could not read the remote file's size. Check that the source is a readable file and retry env read.",
                    code="env_bad_response",
                )
            size = int(probe[0])
            if len(probe) != (2 if size > cap else 1):
                raise BridgeError("Unexpected file size receipt. Retry env read.", code="env_bad_response")
            if len(probe) > 1:
                head_dir = probe[1]
                if not _PULL_DIR_RE.fullmatch(head_dir):
                    raise BridgeError(
                        "The environment returned an unexpected directory. Check the source and retry env read.",
                        code="env_bad_response",
                    )
                try:
                    data = self.service.read_file(env, head_dir + "/head")
                finally:
                    self._cleanup(head_dir)
            else:
                data = self.service.read_file(env, target)
            if len(data) != min(size, cap):
                raise BridgeError(
                    "ReadFile size differs from stat. Check the file and retry env read.", code="env_bad_response"
                )
            out: dict[str, Any] = {"target": self.target.describe(), "path": target, "bytes": size}
            body, out["truncated"] = data[:cap], size > cap or len(data) > cap
            text = _utf8_prefix(body, out["truncated"])
            if text is not None:
                out.update(encoding="utf-8", text=text)
            else:
                out.update(encoding="base64", data_base64=base64.b64encode(body).decode("ascii"))
            return out

        return self._audited("read", run, path_sha256=_sha(target))

    def write(self, path: str, data: bytes) -> dict[str, Any]:
        self._allow("write")
        target = remote_path(path)
        return self._audited("write", lambda: self._put(target, data), path_sha256=_sha(target))

    def ls(self, path: str) -> dict[str, Any]:
        self._allow("ls")
        target = remote_path(path)

        def run() -> dict[str, Any]:
            entries = self.service.read_directory(self.target.env_id, target)
            return {"target": self.target.describe(), "path": target, "entries": entries, "count": len(entries)}

        return self._audited("ls", run, path_sha256=_sha(target))

    # bulk transfer with integrity checks

    def _cleanup(self, remote_dir: str) -> None:
        """Best-effort removal of a staging directory; a failure here never hides the verb's own result."""
        try:
            self.service.execute(self.target.env_id, ["rm", "-rf", "--", remote_dir], timeout_ms=60_000)
        except Exception:  # noqa: BLE001
            pass

    def _put(self, target: str, data: bytes, *, mode: str = "") -> dict[str, Any]:
        """Write into a private staging directory beside the target, verify the sha256 there, then rename
        onto the target. Data larger than one chunk travels as numbered parts concatenated remotely. The
        staging directory is removed whatever happens."""
        env = self.target.env_id
        start = time.monotonic()
        digest = hashlib.sha256(data).hexdigest()
        parent = posixpath.dirname(target) or "/"
        prefix = posixpath.join(parent, ".dot_bridge-partial.")
        stage = self._check(
            ["bash", "-c", PUT_STAGE_SCRIPT, "_", parent, prefix + "XXXXXXXXXX"], "stage upload"
        ).rstrip("\n")
        rest = stage[len(prefix) :]
        if not stage.startswith(prefix) or len(rest) != 10 or not rest.isalnum():
            raise BridgeError(
                "mktemp returned an unexpected directory. Check the remote destination directory and retry the upload.",
                code="env_bad_response",
            )
        parts = max(1, math.ceil(len(data) / self.chunk_bytes))
        try:
            upload = time.monotonic()
            if parts == 1:
                upload_file(self.service, env, stage + "/data", data, self.service.write_file)
            else:
                for n in range(parts):
                    chunk = data[n * self.chunk_bytes : (n + 1) * self.chunk_bytes]
                    upload_file(self.service, env, f"{stage}/p.{n:06d}", chunk, self.service.write_file)
            transfer = time.monotonic() - upload
            res = self.service.execute(
                env,
                ["bash", "-c", PUT_FINALIZE_SCRIPT, "_", stage, target, digest, str(parts), mode],
                timeout_ms=120_000,
                output_bytes_cap=DEFAULT_OUTPUT_CAP,
            )
            if res["exit_code"] == EXIT_SHA_MISMATCH:
                raise BridgeError(
                    "Upload integrity check failed (sha256 mismatch). The destination was not replaced. Retry the upload.",
                    code="env_integrity",
                )
            if res["exit_code"] == EXIT_TARGET_IS_DIR:
                raise BridgeError("The target is a directory; name a file path.", code="env_target_is_directory")
            if res["exit_code"] is None:
                raise BridgeError(
                    "Upload finalization returned no exit code. Check the destination file before repeating the upload.",
                    code="exit_code_missing",
                )
            if res["exit_code"] != 0:
                raise BridgeError(
                    f"Upload finalization failed in the environment (exit {res['exit_code']}). Check destination permissions and free space.",
                    code="env_command_failed",
                )
        except BaseException:
            self._cleanup(stage)
            raise
        out = {"target": self.target.describe(), "path": target, "bytes": len(data), "parts": parts, "sha256": digest}
        if self.timings:
            out.update(rpc_ms=round(transfer * 1000), staging_ms=round((time.monotonic() - start - transfer) * 1000))
        return out

    def push(self, local: Path, remote: str) -> dict[str, Any]:
        self._allow("push")
        target = remote_path(remote)
        path = Path(local)
        data = path.read_bytes()
        # A new remote file takes the local file's permission bits (the executable bit on scripts);
        # Windows has none worth carrying.
        mode = format(path.stat().st_mode & 0o777, "o") if os.name != "nt" else ""
        return self._audited("push", lambda: self._put(target, data, mode=mode), path_sha256=_sha(target))

    def pull(self, remote: str, local: Path, *, force: bool = False) -> dict[str, Any]:
        self._allow("pull")
        source = remote_path(remote)
        dest = Path(local)
        if dest.is_dir():
            raise ValidationError(f"{dest} is a directory. Choose a local file path.")
        if dest.exists() and not force:
            raise ValidationError(f"{dest} exists; pass --force to replace it.")

        def run() -> dict[str, Any]:
            env = self.target.env_id
            meta = self._check(["bash", "-c", STAT_SCRIPT, "_", source], "stat").splitlines()
            size_text = meta[0].strip() if meta else ""
            digest = _sha_of(meta[1]) if len(meta) > 1 else None
            if not size_text.isdigit() or digest is None:
                raise BridgeError(
                    "Could not read the remote file's size and hash. Check the source file and retry env pull.",
                    code="env_bad_response",
                )
            size = int(size_text)
            parts = max(1, math.ceil(size / self.chunk_bytes))
            if parts == 1:
                data = self.service.read_file(env, source)
            else:
                tmp = self._check(["bash", "-c", SPLIT_SCRIPT, "_", str(self.chunk_bytes), source], "split").strip()
                if not _PULL_DIR_RE.fullmatch(tmp):
                    raise BridgeError(
                        "split returned an unexpected directory. Check free space under /tmp on the lease and retry the pull.",
                        code="env_bad_response",
                    )
                try:
                    data = b"".join(self.service.read_file(env, f"{tmp}/p.{n:06d}") for n in range(parts))
                finally:
                    self._cleanup(tmp)
            # Count what arrived; a declared size is never trusted on its own.
            if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
                raise BridgeError(
                    "Download integrity check failed (size or sha256 mismatch). Stop writers to the source and retry the pull.",
                    code="env_integrity",
                )
            _write_local(dest, data, force=force)
            return {"target": self.target.describe(), "path": source, "bytes": size, "parts": parts, "sha256": digest}

        return self._audited("pull", run, path_sha256=_sha(source))


def _write_local(dest: Path, data: bytes, *, force: bool) -> None:
    """Write `data` to a fresh, uniquely named sibling (O_EXCL: an existing file or symlink there is never
    opened), then publish it. Without `force` the publish is a hard link, which fails if the destination
    appeared meanwhile; with it, an atomic replace."""
    make_directory(dest.parent, parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    for _ in range(16):
        tmp = dest.with_name(f".{dest.name}.{secrets.token_hex(6)}{PARTIAL_SUFFIX}")
        try:
            fd = os.open(str(tmp), flags, creation_mode(dest, 0o666))
            break
        except FileExistsError:
            continue
    else:
        raise BridgeError(
            "Could not create a temporary file beside the destination. Choose another writable local directory.",
            code="local_io",
        )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if force:
            atomic_replace(tmp, dest)
            return
        try:
            os.link(tmp, dest)
        except FileExistsError:
            raise ValidationError(f"{dest} exists; pass --force to replace it.") from None
        except OSError:
            # No hard links on this filesystem: the narrow check-then-rename window is all that is left.
            if os.path.lexists(dest):
                raise ValidationError(f"{dest} exists; pass --force to replace it.") from None
            atomic_replace(tmp, dest)
    finally:
        try:
            if os.path.lexists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


def history(home: Path, limit: int = 50) -> dict[str, Any]:
    rows = AuditLog(home).tail(limit)
    return {"entries": rows, "count": len(rows)}


def open_target(
    home: Path,
    backend: Any,
    asb: Any,
    *,
    worker: str | None = None,
    target: str | None = None,
    owner=None,
    **kwargs: Any,
) -> EnvAccess:
    def resolve():
        timings = {}
        token = _timings.set(timings)
        start = time.monotonic()
        attachment = _Attachment(home)
        try:
            selected = resolve_target(
                home, backend, asb, worker=worker, target=target, owner=owner, attachment=attachment
            )
            attachment.validate()
            timings["attach_ms"] = round((time.monotonic() - start) * 1000)
            return selected, attachment, timings
        except Exception:
            attachment.discard()
            raise
        finally:
            _timings.reset(token)

    selected, attachment, timings = resolve()
    access = EnvAccess(home, asb, selected, **kwargs)
    access.timings = timings
    access.attachment = attachment

    def refresh():
        current, fresh, measured = resolve()
        if current != selected or fresh.binding != attachment.binding:
            fresh.discard()
            raise BridgeError(
                "Managed attachment changed. Recheck env status with the original --worker before retrying.",
                code="environment_unverified",
            )
        fresh.refresh = refresh
        if current.service is not None:
            access.service = current.service
        access.attachment = fresh
        access.timings = measured

    if attachment.check:
        attachment.refresh = refresh
    return access


# Standalone leases survive a CLI process. There is no upstream draft inventory.
_HANDLE = re.compile(r"env-[0-9a-f]{32}")


def _computer_inventory(backend):
    from .compute_errors import InventoryReadError, Outcome, classify_failure
    from .errors import SignInMissing, UpstreamForbidden

    incomplete = "Incomplete computer inventory. Check connected computers before retrying."
    try:
        listed = backend.list_computers(include_cloud=True)
    except (AuthError, SignInMissing, UpstreamForbidden):
        raise  # Keep the diagnosis and recovery command from the authentication layer.
    except Exception as exc:
        status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
        detail = f" (HTTP {status})" if type(status) is int and 100 <= status < 600 else ""
        if classify_failure(exc) == Outcome.TRANSIENT:
            raise InventoryReadError(
                f"The computer inventory service is temporarily unavailable{detail}. Retry shortly.",
                reason="computer_inventory_unavailable",
            ) from exc
        if isinstance(exc, BridgeError) and exc.code != "backend_error":
            raise
        raise InventoryReadError(
            f"The computer inventory request failed{detail}. Retry or run dot_bridge doctor --live.",
            reason="computer_inventory_unavailable",
        ) from exc
    keys = [k for k in ("items", "computers") if isinstance(listed, dict) and k in listed]
    if (
        len(keys) != 1
        or not isinstance(listed[keys[0]], list)
        or any(listed.get(k, False) is not False for k in ("has_more", "hasMore", "partial"))
        or any(
            listed.get(k) for k in ("next_cursor", "nextCursor", "next", "error", "next_page_token", "nextPageToken")
        )
    ):
        raise InventoryReadError(incomplete)
    return [row for row in listed[keys[0]] if not _unprovisioned_cloud(listed, row)]


def _unprovisioned_cloud(listed, row):
    """A Dot whose cloud workspace was never provisioned lists its `openai_cloud` row with a null id (#158).

    It has no environment, so it cannot be an attachment or an account computer. Drop it only when the
    listing's own `cloud_environment_id` agrees that there is none; any other row without an id still refuses."""
    ids = [row[k] for k in ("environmentId", "environment_id") if isinstance(row, dict) and k in row]
    return (
        isinstance(row, dict)
        and row.get("kind") == "openai_cloud"
        and bool(ids)
        and all(v is None for v in ids)
        and "cloud_environment_id" in listed
        and listed.get("cloud_environment_id") is None
        and listed.get("cloudEnvironmentId") is None
    )


def _verified_computers(backend):
    """Only PCs and the built-in workspace can remain when managed capacity is clear."""
    seen = set()
    for computer in _computer_inventory(backend):
        identity = _environment_id(computer)
        if identity in seen or computer.get("kind") not in ("user", "openai_cloud"):
            raise BridgeError(
                "Computer inventory is ambiguous. Inspect dot_bridge dot computers and retry when each computer appears once with a known kind.",
                code="environment_unverified",
                details={"reason": "inventory_ambiguous"},
            )
        seen.add(identity)
    return seen


_timings = ContextVar("attachment_timings", default=None)


def _timed_inventory(backend):
    start = time.monotonic()
    items = _computer_inventory(backend)
    ids = {_environment_id(item) for item in items}
    if len(ids) != len(items):
        raise BridgeError(
            "Duplicate computer inventory. Inspect dot_bridge dot computers and retry when each computer appears once.",
            code="environment_unverified",
        )
    if (timings := _timings.get()) is not None:
        timings["inventory_ms"] = round((time.monotonic() - start) * 1000)
    return ids


def _other_environments(backend, candidates):
    return candidates - _timed_inventory(backend)


def _check_attachment(lease, backend, asb, attachment=None):
    env = lease.get("environment_id")
    if lease["mode"] == "fork":
        attached = managed_environment_id(asb, backend, lease["thread_id"], attachment=attachment)
        if not attached or (env and attached != env):
            raise BridgeError(
                "Missing or changed managed attachment. Repeat dot_bridge env status with the original --worker value in its owning profile.",
                code="environment_unverified",
            )
        return attached
    if attachment and attachment.proof and env:
        return attachment.match({env})
    if not env or not _other_environments(backend, {env}):
        raise BridgeError(
            "Unverified draft environment. Check dot_bridge dot computers, then repeat env status with the original --worker value.",
            code="environment_unverified",
        )
    if attachment:
        attachment.remember({env}, env)
    return env


def agent_lifecycle(home, row, history=None):
    if (row.get("environment") or {}).get("mode") != "managed":
        return {}
    started = row.get("container_started_s")
    state = (
        "releasing"
        if row.get("yielding")
        else "cleanup_pending"
        if row.get("status") == "cleanup_pending"
        else "released"
        if row.get("released")
        else "held"
        if started
        else "pending"
    )
    activity = {}
    if started:
        from .worker_plane import key_hash

        keys = {_sha(key_hash(f"agent:{row['id']}:{h}")[:12]) for h in row["helpers"]}
        for event in history if history is not None else AuditLog(home).tail(4096):
            if event.get("worker_hash") in keys and event.get("ok") and event.get("ts") and event.get("verb"):
                activity[event["verb"]] = event["ts"]
        if row.get("turns"):
            activity["turn"] = row["turns"][-1].get("completed_at")
        activity.update(row.get("container_activity", {}))
    result = lifecycle(started, state, "managed", activity)
    if started and row.get("released_s"):
        result["age_s"] = max(0, int(row["released_s"] - started))
    return {"lifecycle": result}


def lifecycle(started, state, mode, activity=None):
    return {
        "mode": mode,
        "state": state,
        "age_s": max(0, int(time.time() - started)) if started else None,
        "last_activity": activity or {},
    }


# A draft create call times out after 120 s. A lease with no receipt is judged only after this long, so a
# late create cannot land after the lease was released (GitHub issue 54).
ORPHAN_GRACE_S = 60
RECHECK_S = 30
# How long `compute up` works on an ended lease that still holds its configuration.
ENDED_LEASE_BUDGET_S = 150
# A reader can meet the moment in which a writer replaces the lease map.
REGISTRY_READS = 6
REGISTRY_READ_WAIT_S = 0.2
# A store of the first lease waits at most this long for its own locks.
FIRST_STORE_S = 15
RECOVERY_BUDGET_S = 10
# A probe of the gateway holds a lease for up to RECOVERY_BUDGET_S. A closing session cannot wait that long.
STOP_WAIT_S = {"stop": RECOVERY_BUDGET_S + 5, "close": 2}
FENCE_AFTER_S = 3600
STOPPED_RETENTION_S = 24 * 3600  # Local reservation policy after a stopped observation.
DRAFT_SETTLE_S = 180.0
ONBOARDING_DELETE_WAIT_S = 75.0


def _age(since):
    if type(since) in (int, float) and math.isfinite(since):
        return max(0, int(time.time() - since))
    return None


def _recovery_ref(scope, key, record):
    if scope == "lease":
        # Poll timestamps can change between status and an operator's recheck.
        record = {
            k: v
            for k, v in record.items()
            if k not in ("last_phase", "observed_at", "next_check", "observation_failed")
        }
    return "managed-" + _sha(json.dumps([scope, key, record], sort_keys=True), 32)


def _stopped_since(row):
    if row.get("last_phase") == "stopped":
        from .fork_ledger import epoch_of

        return row.get("stopped_since") or epoch_of(row.get("observed_at"))


def _record_phase(row, phase):
    if phase == "stopped":
        row["stopped_since"] = _stopped_since(row) or time.time()
    else:
        row.pop("stopped_since", None)
        row.pop("release_pending", None)
    row.update(last_phase=phase, observed_at=_now_iso())


def create_unknown(row):
    """The service never confirmed the container of this lease. Nobody knows yet whether it exists.

    Compute leases have their own rule and their own commands (compute_draft.reply_lost)."""
    known = ("compute", "draft_id", "environment_id", "thread_id", "onboarding_thread")
    return row.get("mode") == "draft" and bool(row.get("create_intent")) and not any(row.get(k) for k in known)


def _unknown_create_action(row, worker):
    from .found_container import text

    if found := text(row):
        look = f"To look now, run dot_bridge env gc --recheck {worker}."
        return f"The service did not confirm the new container. {found} {look}"
    # An earlier check cannot tell a late container from no container.
    age = _age(row.get("create_at", row.get("created")))
    when = "Run"
    if age is not None and age <= DRAFT_SETTLE_S:
        due = dt.datetime.fromtimestamp(row.get("create_at", row.get("created")) + DRAFT_SETTLE_S + 1, dt.UTC)
        when = f"After {due:%H:%M:%S} UTC, run"
    from .compute_draft import unseen_text, unseen_until

    return (
        f"{unseen_text(None if age is None else unseen_until(row))} "
        f"{when} dot_bridge env gc --recheck {worker}. It checks only this request. "
        "An open worker server or gateway also checks by itself from then on."
    )


# The releases before 0.2.0 can share this home, for example under a tool that extends their drafts. They do not know
# outputs, and their env gc, doctor and env stop would end a leased machine before its files are copied. Each of them
# leaves a row with this field alone, or only marks it as ending, and then the lease timer copies and ends it.
OTHER_RELEASES = "a leased machine of 0.2.0 or later"


def _next_look(worker, home):
    """(who looks again, the command that does it now). A gateway is named only if one runs for this home."""
    from .status import gateway_lease_active

    call = "dot_bridge env gc" + (f" --recheck {worker}" if worker else "")
    try:
        gateway = home is not None and gateway_lease_active(Path(home) / ".dot_bridge")
    except OSError:
        gateway = False
    again = f"The running gateway checks again every {RECHECK_S} s. To check now" if gateway else "To check again"
    return f"{again}, run {call}.", call


def cleanup_report(row, worker=None, *, home=None):
    phase = row.get("last_phase") or "unknown"
    if row.get("reservation_released"):
        return dict(
            state="unverified_stopped",
            phase=phase,
            observation="last_known",
            age_s=_age(_stopped_since(row)),
            recovery="Local reservation released. The stop record is retained.",
            next_call=f"dot_bridge env gc --forget {worker} --dry-run" if worker else None,
        )
    reason = row.get("cleanup_reason", "termination_unverified")
    if row.get("release_pending"):
        reason = "release_pending"
        action = "Local reservation release is pending. Recheck this lease."
        next_call = f"dot_bridge env gc --recheck {worker}" if worker else None
    elif worker and create_unknown(row):
        reason = "create_unconfirmed"
        action = _unknown_create_action(row, worker)
        next_call = f"dot_bridge env gc --recheck {worker}"
    elif row.get("account_changed"):
        reason = "account_changed"
        action = "Restore the original account in this profile. Then run dot_bridge env gc."
        next_call = None
    elif row.get("create_look") and not row.get("draft_id"):
        from .found_container import text

        reason = "create_unconfirmed"
        action = text(row)
        next_call = f"dot_bridge env gc --recheck {worker}" if worker else None
    elif row.get("identity_conflict") and "compute" not in row:
        action = "Onboarding identities conflict. Ask cloud support to check the original draft."
        next_call = None
    elif row.get("approval_conflict"):
        action = "The approval receipt does not match. Ask cloud support to check the original approval."
        next_call = None
    elif row.get("observation_failed"):
        look, next_call = _next_look(worker, home)
        action = f"The status lookup failed. {look}"
    elif row.get("approval") and not row.get("published") and not row.get("approval_failed"):
        from .cloud_worker_env import name_update_calls

        # A compute publication is reconciled through compute's own configuration, never the shared update.
        name = row.get("config_name")
        action = name_update_calls(
            "Run dot_bridge configuration update to reconcile the original approval.", name, home
        )
        next_call = name_update_calls("dot_bridge configuration update", name, home)
    elif reason == "configuration_deleted" and phase != "deleted":
        from .compute_draft import deleted_text

        action = deleted_text((row.get("compute") or {}).get("grant"))
        next_call = None
    elif (
        reason in ("non_editable", "approved", "legacy_closed", "missing_approval_receipt", "deletion_unconfirmed")
        and phase != "deleted"
    ):
        look, call = _next_look(worker, home)
        action = f"No support request is needed. {look}"
        next_call = None
        if worker and row.get("closed") and not row.get("onboarding_thread") and row.get("discard_revision") is None:
            next_call = call
    else:
        action, next_call = _next_look(worker, home)
    return {
        "state": "cleanup_pending",
        "phase": phase,
        "age_s": _age(_stopped_since(row) or row.get("cleanup_since", row.get("created"))),
        "recheck_interval_s": RECHECK_S,
        "reason": reason,
        "observation": "stale" if row.get("observation_failed") else "last_known",
        **({"completion_error": row["completion_error"]} if row.get("completion_error") else {}),
        "next_call": next_call,
        **({"observed_at": row["observed_at"]} if row.get("observed_at") else {}),
        **({"publication": "published"} if row.get("published") else {}),
        **({"stale_base": True} if row.get("legacy_predecessor") else {}),
        "recovery": f"Environment cleanup remains pending (phase {phase}). {action}",
        **({"next_check": row["next_check"]} if "next_check" in row else {}),
    }


def _slot_name(row):
    if row["mode"] == "fork":
        return "The fork slot"
    name = ((row.get("compute") or {}).get("publication") or {}).get("name")
    return f"Configuration {name!r}" if name else "A draft configuration"


def held_by(owner, lease):
    """What a refusal says about the lease in the way: (who, its state, the command that ends it)."""
    from .compute_draft import other_build, own_end, reply_lost
    from .compute_lifecycle import lifetime_text
    from .compute_session import alias_of

    member = lease.get("compute") or {}
    alias = alias_of(member)
    who = owner + (f" ({alias})" if alias else "")
    command = None
    if member and other_build(lease):
        state = "made by another build of dot_bridge"
    elif reply_lost(lease):
        due = clock_text(lease.get("create_at", lease.get("created", 0)) + DRAFT_SETTLE_S)
        state = f"a start that the service did not confirm, which the lease timer settles from {due} on"
        if lease.get("create_look"):
            state = "a start that the service did not confirm, whose configuration has a container that is left alone"
        command = f"dot_bridge compute reap {owner}"
    elif lease.get("state") == "cleanup_pending":
        state = "its retirement is not finished"
        command = f"dot_bridge compute reap {owner}" if member else f"dot_bridge env gc --recheck {owner}"
    elif member.get("stopped_since"):
        end = own_end(member.get("grant"))
        state = f"stopped by the service, which can start it again with its files until its grant ends {end}"
    elif member.get("replaced"):
        state = "its machine was replaced by the platform"
    elif isinstance(member.get("grant"), (int, float)):
        state = f"{lease.get('state')}, {lifetime_text(lease, member['grant'], time.time())}"
    else:
        state = str(lease.get("state"))
    return who, state, command


def taken_name(home, name, rows):
    """The refusal of a name that another lease of this profile holds, or None."""
    from .compute_errors import ConfirmedRefusal
    from .compute_session import alias_of
    from .slot_holders import holder as slot_holder

    owner = next((handle for handle, lease in rows.items() if alias_of(lease.get("compute")) == name), None)
    if owner is None:
        return None
    _, state, command = held_by(owner, rows[owner])
    advice = f" To finish cleanup, run {command}." if command else ""
    setups = (rows[owner].get("compute") or {}).get("setup_requests") or {}
    if rows[owner].get("state") == "running" and any("result" not in setup for setup in setups.values()):
        from .msys_paths import bridge_command

        words = ["compute", "up", "--resume", name, "--setup", "FILE"]
        line = bridge_command(["dot_bridge", "--codex-home", str(Path(home).resolve()), *words])
        advice += f" Its setup did not end on this PC. To go on with it, run {line} with the same script."
    return ConfirmedRefusal(
        f"The name {name} belongs to {owner}, {state}. Choose another name.{advice}",
        code="compute_name_taken",
        details={
            "reason": "compute_name_taken",
            "holder": owner,
            "label": slot_holder(home, owner, rows[owner].get("mode")),
        },
    )


def held_slot(home, row, owner, lease):
    """Name the lease that holds a configuration, its state and the command that frees it.

    `label` is its public label. A session that may not see the lease gets another text (mcp_compute)."""
    from .compute_errors import ConfirmedRefusal
    from .slot_holders import holder as slot_holder

    from .slot_holders import reservation_facts, reservation_text

    who, state, command = held_by(owner, lease)
    label = slot_holder(home, owner, lease["mode"])
    since = clock_text(lease["created"]) if lease.get("created") else None
    facts = reservation_facts(home, None, dict(acquired_at=since), label)
    advice = (
        f"Free it with {command}, or name another configuration."
        if command
        else "Name another configuration or wait for this lease to end."
    )
    return ConfirmedRefusal(
        f"{_slot_name(row)} already has a lease: {who}, {state}. This is a rule of the bridge (one lease for each "
        f"configuration), not a limit of the service. {advice} " + reservation_text(dict(holder=label, **facts)),
        code="compute_slot_held",
        details={"reason": "compute_slot_held", "holder": owner, "label": label},
    )


def paused_slot(home, root, row, slot, exc):
    """Name the local back-off, or the holder outside this profile's leases if its label is verified."""
    from .compute_errors import ConfirmedRefusal
    from .slot_holders import shared_holder

    if held := slot.holder():
        from .slot_holders import reservation_facts, reservation_text

        label = shared_holder(home, slot.dir, held, member_root=root)
        who = (
            f"{label['handle']} ({label['kind']}, profile {label['profile']})"
            if label["handle"]
            else "a holder that no profile of this user confirms"
        )
        return ConfirmedRefusal(
            f"{_slot_name(row)} is reserved by {who}. Name another configuration. "
            + reservation_text(dict(holder=label, **reservation_facts(home, slot, held, label))),
            code="compute_slot_held",
            details={"reason": "compute_slot_held", "label": label},
        )
    left = slot.cooldown_left()
    if left <= 0:
        return exc
    refused = slot._cooldown().get("refused_at")
    cause = f"the service refused capacity at {clock_text(refused)}" if refused else "of an earlier refusal"
    return CloudEnvBusyError(
        f"{_slot_name(row)} waits {math.ceil(left)} s more, until {clock_text(time.time() + left)}, because {cause}. "
        "This is a back-off of the bridge on this PC, not a limit of the service. Other configurations can start.",
        retry_after=math.ceil(left),
        details={"reason": "local_cooldown"},
    )


def free_ended(manager, config=None, *, only=None):
    """An expired or stopped lease never blocks its configuration or its name, even when its timer is gone."""
    from .compute_draft import grant_ended, undispatched

    for handle, prior in manager.records(errors={}).items():
        member = prior.get("compute")
        blocking = handle == only if only else prior.get("environment_config_id") == config
        if not isinstance(member, dict) or not blocking or (undispatched(prior) and not only):
            continue
        if prior.get("state") == "running" and not grant_ended(prior, 0) and not member.get("stopped_since"):
            continue
        try:
            with request_deadline(time.monotonic() + ENDED_LEASE_BUDGET_S):
                manager._check_lease(handle, prior, force=True, wait=5)
        except Exception:  # noqa: BLE001 - the refusal names this lease and its state
            pass


def undone(exc):
    """The service never got this request, or turned it away before it made anything."""
    from .asb import rejected_before_commit

    return momentary(exc) and rejected_before_commit(exc)


def newer_looks_after(manager, worker):
    """A newer program of this PC put a kit into this guest that we do not know. An app or a gateway from before the
    update then does not even take the lock. The lease timer goes on with what needs no kit, the renewal first."""
    from . import compute_record
    from .compute_guest import of_another_version

    row = manager.record(worker) or {}
    return bool(
        not compute_record.in_timer
        and row.get("state") == "running"
        and isinstance(row.get("compute"), dict)
        and of_another_version(row["compute"])
        and not manager._stop_request(worker).exists()
    )


class Environments:
    """Direct EnvironmentService leases. Never acquire a worker or submit a model turn."""

    def __init__(self, home, backend, asb):
        self.home, self.backend, self.asb = home, backend, asb
        self.path = home / ".dot_bridge" / "env" / "leases.json"
        self.lock = LeaseFileLock(str(self.path) + ".lock", timeout=15, mode=0o600)
        self.legacy_slot = ContainerLock(home)
        self.service = EnvService(asb)
        self.compute_release_owners = {}

    @functools.cached_property
    def registry_directory(self):
        from .worker_plane import _registry_directory

        return _registry_directory()

    @property
    def slot(self):
        return ContainerLock.compute(compute_root(self.home, self.asb))

    def _reservation(self, row):
        if "account" not in row:
            return self.legacy_slot
        root = compute_root(self.home, self.asb)
        if root.name != row["account"]:
            row["account_changed"] = True
            from .reservations import account_warnings

            warnings = account_warnings(self, root)
            detail = " ".join(item["detail"] for item in warnings.get("previous_reservations", ()))
            raise BridgeError(
                "Compute account changed. Restore the original account before running dot_bridge env gc. " + detail,
                code="environment_unverified",
            )
        row.pop("account_changed", None)
        return ContainerLock.compute(root, row["environment_config_id"] if row["mode"] == "draft" else None)

    def _read_lease_map(self):
        """One complete version of the map. Writers replace the file, so a failed read is repeated, bounded."""
        attempt, first_store, busy = 0, None, None
        deadline = current_deadline()
        while attempt < REGISTRY_READS:
            if attempt or first_store is not None:
                delay = REGISTRY_READ_WAIT_S
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise BridgeError(
                            "The lease list did not become readable in time. Check the lease status again.",
                            code="timeout",
                        )
                    delay = min(delay, remaining)
                time.sleep(delay)
            busy = None
            try:
                rows = json.loads(read_shared(self.path, deadline=deadline))
                if isinstance(rows, dict):
                    return rows
                break
            except FileNotFoundError:
                if self._no_map():
                    return {}
                # Somebody holds the lock and there is no list: the first lease of this profile is being stored.
                if first_store is None:
                    first_store = time.monotonic()
                if time.monotonic() - first_store < FIRST_STORE_S:
                    continue
                from .lock_holder import refusal

                raise BridgeError(
                    "This profile has no lease list, and another command works on it now. It can be the first lease. "
                    + refusal(self.lock.lock_file),
                    code="busy",
                ) from None
            except (ValueError, OSError) as exc:
                busy = exc if in_use(exc) else None
            attempt += 1
        if busy:
            raise BridgeError(
                f"Another program keeps {self.path.name} in use. The list itself is not in question. Close that "
                "program, for example a virus scan, and repeat the command.",
                code="busy",
            ) from busy
        raise BridgeError(
            "Cannot read environment leases. Check read access to the profile's lease registry. Preserve the file before restoring a verified backup.",
            code="invalid_registry",
        )

    def _no_map(self):
        """No lease was stored yet. On Windows the file can also be missing for a moment while a writer replaces it,
        and every writer holds the lock. Without the lock file there was none."""
        if not os.path.exists(self.lock.lock_file):
            return True
        try:
            with self.lock.acquire(timeout=0):
                return not self.path.exists()
        except Timeout:
            return False

    @staticmethod
    def _validate_record(worker, row):
        if (
            not _HANDLE.fullmatch(worker)
            or not isinstance(row, dict)
            or row.get("mode") not in ("fork", "draft")
            or "compute" in row
            and not isinstance(row["compute"], dict)
        ):
            raise BridgeError(
                "Invalid environment lease record. Preserve the registry and restore a verified backup.",
                code="invalid_registry",
            )
        # Older releases persisted the final state before releasing the slot.
        if row.get("state") == "unverified_stopped" and not row.get("reservation_released"):
            return dict(row, state="cleanup_pending", release_pending=True)
        return LeaseRow(recorded_settings(row)) if isinstance(row.get("compute"), dict) else row

    def records(self, *, errors=None, alias=None):
        from .compute_session import lease_names

        rows = {}
        for worker, value in self._read_lease_map().items():
            if alias is not None and alias not in lease_names(value):
                continue
            try:
                rows[worker] = self._validate_record(worker, value)
            except BridgeError as exc:
                if errors is None:
                    raise
                # Do not reflect an unvalidated name in diagnostics.
                name = worker if _HANDLE.fullmatch(worker) else "(invalid handle)"
                errors["lease " + name] = exc.code
        return rows

    def record(self, worker):
        rows = self._read_lease_map()
        return self._validate_record(worker, rows[worker]) if worker in rows else None

    def _save(self, rows):
        from .sessions import _atomic_write_json

        from .compute_network import has_custom_endpoint

        # A damaged row of another lease stays as it is and never stops this write.
        members = [row.get("compute") for row in rows.values() if isinstance(row, dict)]
        if any(isinstance(member, dict) and has_custom_endpoint(member) for member in members):
            _atomic_write_json(self.path, rows, require_private=True)
        else:
            _atomic_write_json(self.path, rows)

    def _stop_request(self, worker):
        return self.path.parent / (worker + ".stop")

    def _ask_stop(self, worker, owner):
        """Another operation holds the lease of this owner. Write the stop down for whoever comes next."""
        row = self.record(worker)
        if not row or row.get("owner") != (_sha(owner, 64) if owner is not None else None):
            return False
        if "compute" in row and row.get("state") == "running":
            from .compute_lifecycle import request_retirement

            request_retirement(self, worker, False)
        elif row.get("state") in ("starting", "running"):
            atomic_write_text(self._stop_request(worker), str(time.time()))
        return True

    def _leaving(self, worker, row):
        """Turn a stop that could not be stored into the state of the lease. The caller holds the operation lock."""
        if row.get("state") != "running" or not self._stop_request(worker).exists():
            return False
        row["state"] = "cleanup_pending"
        row.setdefault("cleanup_since", time.time())
        self._store(worker, row)
        return True

    def _at_work(self, worker, row, exc):
        """A machine that runs is no cleanup, also while another process holds its lock or a check of it fails. The
        same holds for a start in another process. Only a lease that is to end is one."""
        if row.get("state") == "starting":
            return isinstance(exc, Timeout)
        return row.get("state") == "running" and not self._stop_request(worker).exists()

    def busy(self, worker):
        """Whether a process works on this lease now, for example its start."""
        try:
            with self._operation(worker):
                return False
        except Timeout:
            return True

    def _operation(self, worker, kind=None):
        if not isinstance(worker, str) or not _HANDLE.fullmatch(worker):
            raise BridgeError(
                "Use the env- handle returned by dot_bridge env start in this profile.", code="unknown_id"
            )
        if kind is None:
            return WorkLock(self.path.parent / (worker + ".lock"))
        return LeaseFileLock(str(self.path.parent / f"{worker}.{kind}.lock"), timeout=0, mode=0o600)

    def _lease_lock(self, worker, kind):
        """A second lock of the same lease, for work that never waits for the operation lock."""
        return self._operation(worker, kind)

    def work_holder(self, worker):
        """Who holds the operation lock of a compute lease, what it does and since when."""
        return holder(self.path.parent / (worker + ".lock"))

    def _store(self, worker, row, *, cancel_saved_retirement=None):
        # Only the operation lock spans RPCs. Merge concurrent updates to unrelated handles.
        from .worker_plane import _check_fork_publication, registry_publication
        from . import fitness_delivery

        if "compute" in (row or {}):
            row.setdefault("identity_conflict", OTHER_RELEASES)  # Also for a machine that a test build made.
        root = self.home / ".dot_bridge" / "workers"
        tid = (row or {}).get("thread_id")
        # 0.1.13: a thread publication is fenced against fork archival. Branch: validate only the rows this
        # write touches, so a broken neighbour cannot block it.
        with self.lock, registry_publication(root, self.registry_directory) if tid else nullcontext():
            if tid:
                _check_fork_publication(self.registry_directory, {tid})
            rows = self._read_lease_map()
            pending_fitness = fitness_delivery.seal(self.home, rows)
            if worker in rows:
                stored = self._validate_record(worker, rows[worker])
                if isinstance(stored, LeaseRow):
                    rows[worker] = stored
            if row is not None:
                self._validate_record(worker, row)
                if isinstance(row, LeaseRow) and rows.get(worker) != row.base:
                    from .compute_draft import LeaseRowChanged

                    # Others stored a proof, a ticket or a new deadline since this row was read.
                    if worker not in rows or not reconcile(row, rows[worker]):
                        raise LeaseRowChanged(
                            f"Compute lease changed. Read the current state with dot_bridge compute status {worker} before retrying.",
                            code="environment_unverified",
                        )
                # A certifying child can publish a refusal while its SSH parent holds the
                # operation lock. No subsequent store may restore the parent's old revision.
                previous = rows.get(worker, {}).get("compute") or {}
                if previous.get("admission_revision", 0) > (row.get("compute") or {}).get("admission_revision", 0):
                    from .compute_draft import LeaseRowChanged

                    raise LeaseRowChanged(
                        f"Compute admission changed. Read the current state with dot_bridge compute status {worker} before retrying.",
                        code="environment_unverified",
                    )
            from .managed_usage import save_interval

            before_write = rows.get(worker)
            save_interval(self.path.parent, worker, before_write, row)
            from .compute_history import capture

            if row is None:
                rows.pop(worker, None)
            else:
                before = rows.get(worker, {}).get("state")
                if cancel_saved_retirement is not None:
                    # Only the final save check can retract its own intent, before a discard was dispatched.
                    stored = rows.get(worker, {})
                    if not (
                        before == "cleanup_pending"
                        and row.get("state") == "running"
                        and stored.get("compute", {}).get("saved_source") == cancel_saved_retirement
                        and "saved_source" not in row.get("compute", {})
                        and "discard_revision" not in stored
                        and not stored.get("discard_ack")
                    ):
                        raise BridgeError(
                            f"The retirement decision has changed. Read the current state with dot_bridge compute status {worker} before retrying.",
                            code="environment_unverified",
                        )
                elif previous.get("saved_source") != (row.get("compute") or {}).get("saved_source"):
                    # Only a fresh retirement request may introduce a guard. Ordinary writes preserve it.
                    if (
                        previous.get("saved_source") is not None
                        or not isinstance(row, LeaseRow)
                        or before != "running"
                        or row.get("state") != "cleanup_pending"
                    ):
                        raise BridgeError(
                            f"The saved retirement check has changed. Read the current state with dot_bridge compute status {worker} before retrying.",
                            code="environment_unverified",
                        )
                elif before in ("cleanup_pending", "unverified_stopped") and row.get("state") == "running":
                    row["state"] = before  # A lease on its way out never runs again.
                rows[worker] = row
            changes = []
            if row and row.get("compute") and row.get("state") == "running":
                from .compute_draft import service_time
                from .event_sources import lease_changes

                align_running_allocation(row)

                # Historical observations can be malformed. Only the lease store decides
                # whether the actual renewal or worker operation can be committed.
                try:
                    changes = lease_changes(worker, previous, row["compute"], service_time())
                except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
                    pass
            fitness_change = next((c for c in changes if c[0] in ("machine.unfit", "machine.fit")), None)
            if fitness_change:
                fitness_delivery.prepare(self.home, worker, row["compute"], fitness_change, time.time())
                changes.remove(fitness_change)
            if row is not None:
                rows[worker] = for_released_timers(row)
            self._save(rows)
            if row is None:
                capture(self.home, worker, before_write, ended=True, rows=rows)
            else:
                capture(self.home, worker, row, before=before_write)
            if row is None or (row.get("compute") or {}).get("grant") != previous.get("grant"):
                from .lease_space import marker

                with suppress(OSError):
                    marker(self.home, worker).unlink(missing_ok=True)
            if fitness_change:
                pending_fitness = fitness_delivery.seal(self.home, rows)
            if pending_fitness:
                fitness_delivery.notify(self.home)
            if changes:
                from .events import publish

                for change in changes:
                    publish(self.home, *change)
            if row is None or row.get("state") not in ("starting", "running"):
                self._stop_request(worker).unlink(missing_ok=True)
            if isinstance(row, LeaseRow):
                row.rebase()
        if "compute" in (row or before_write or {}) and (self.home / ".dot_bridge/podssh/active.json").exists():
            from .podssh_pool import retire

            retire(self.home, worker, row)

    def target(self, worker, *, owner=None, attachment=None, operation_locked=False):
        row = self.record(worker)
        if not row or (owner is not None and row.get("owner") != _sha(owner, 64)):
            raise BridgeError(
                "This handle is unavailable here. Check the handle, profile and original session before starting another environment.",
                code="cloud_env_expired",
            )
        if row.get("state") != "running" or self._stop_request(worker).exists():
            action = "Call env_status with this worker." if owner else f"Run dot_bridge env status --worker {worker}."
            raise BridgeError(f"This lease is not running. {action}", code="cloud_env_expired")
        if "compute" in row:
            from .compute_admission import LeaseEnvironmentService, authority_check
            from .compute_draft import access, local

            with authority_check(self, worker, row, locked=operation_locked):
                access(self, worker, row)
            if attachment:
                attachment.bind((worker, row), lambda: bool(local(self, worker, row)))
                # Each new operation obtains fresh live reads. Never reuse a legacy attachment cache entry.
                attachment.proof = {}
            from .compute_writers import activity

            service = LeaseEnvironmentService(self, worker, row) if "admission" in row["compute"] else None
            return Target(
                "worker",
                row["environment_id"],
                worker=worker,
                started=row["created"],
                mode="draft",
                service=service,
                writer=functools.partial(activity, self, worker),
            )
        held = self._reservation(row).holder()
        if not held or held.get("session") != worker or held.get("worker") != worker:
            raise BridgeError("Lease owner unverified. Run dot_bridge env gc.", code="environment_unverified")
        if attachment:
            attachment.bind(
                (worker, row, held),
                lambda: self.record(worker) == row and self._reservation(row).holder() == held,
            )
        env = _check_attachment(row, self.backend, self.asb, attachment)
        if self.record(worker) != row or not self._reservation(row).owns(worker):
            raise BridgeError(
                f"Lease changed during attachment. Run dot_bridge env status --worker {worker}.",
                code="environment_unverified",
            )
        name = (row.get("configuration") or {}).get("name")
        return Target("worker", env, worker=worker, started=row["created"], mode=row["mode"], configuration=name)

    def _create(self, pool, row, save):
        from .cloud_worker_env import ConfigService, _field
        from .worker_plane import ORBIT_ORIGINATORS, ForkArchiving, _fork_identity

        if row["mode"] == "draft":
            service = ConfigService(self.asb)
            request = {"environment_config_id": row["environment_config_id"], "start_thread": bool(row.get("snapshot"))}
            if "compute" in row:
                from .compute_draft import check_dispatch, identities, publication, require, service_time

                compute = row["compute"]
                check_dispatch(self, compute["generation"], row)
                cfg = steady("Reading the configuration", lambda: service.read(row["environment_config_id"]))
                check_dispatch(self, compute["generation"], row)
                require(cfg.get("draft") is None, "Compute config has a current draft.")
                require(
                    publication(self, row["environment_config_id"], cfg) == compute["publication"],
                    "Compute configuration changed before dispatch.",
                )
            with self.lock if "compute" in row else nullcontext():
                if "compute" in row:
                    check_dispatch(self, compute["generation"], row)
                    compute["request"] = request
                row["create_intent"] = True
                row["create_at"] = time.time()
                if "compute" in row:
                    compute["service_allocated_at"] = service_time(row["create_at"])
                save()
            from .asb import rejected_before_commit

            def create():
                if "compute" in row:
                    check_dispatch(self, compute["generation"], row)
                return service._call("CREATE_ONBOARDING", request, timeout=120)

            # The durable reservation pins this configuration throughout creation.
            try:
                if "compute" in row:
                    # Only a request that made nothing is sent again.
                    res = steady("The request for a machine", create, safe=undone)
                else:
                    res = create()
            except (BridgeError, TimeoutError, ConnectionError) as exc:
                from .compute_draft import DispatchAuthorityChanged

                sent = not isinstance(exc, DispatchAuthorityChanged) and not rejected_before_commit(exc)
                if sent and getattr(exc, "status_code", None) != 409:
                    self._observe_lost_create(service, row, save, ended=not getattr(exc, "still_running", False))
                raise
            if "compute" in row:
                compute["response"] = res
                save()
                row["draft_id"], row["environment_id"] = identities(row)
                save()
                return None
            if not _field(res, "draft_id") and not _field(res, "environment_id"):
                self._observe_lost_create(service, row, save)
            row.update(draft_id=_field(res, "draft_id"), environment_id=_field(res, "environment_id"))
            if row.get("snapshot"):
                thread = _field(res, "thread_id")
                if isinstance(thread, str) and thread and thread.strip() == thread:
                    row["onboarding_thread"] = thread
            save()
            if row.get("snapshot") and not row.get("onboarding_thread"):
                raise BridgeError(
                    "The snapshot has no onboarding thread. Run dot_bridge env gc.", code="environment_unverified"
                )
            if not all(isinstance(v, str) and v.strip() == v and v for v in (row["draft_id"], row["environment_id"])):
                raise BridgeError("Incomplete draft receipt.", code="environment_unverified")
        else:
            sources = [
                s
                for s in pool.discover_sources()
                if s.originator in ORBIT_ORIGINATORS and s.first_turn_id and not s.archived
            ]
            if not sources:
                raise BridgeError(
                    "No usable source thread for a no-turn fork. Try env start --draft.", code="worker_unavailable"
                )
            envs, config = pool.resolve_environment_config()
            row["configuration"] = {k: config[k] for k in ("source", "fallback", "detail") if k in config}
            # Separate from environment_config_id, which names a draft slot. A selection can change under a lease.
            row["fork_config_id"] = envs[0]["managed"]["environment_config_id"]
            from .asb import rejected_before_commit

            for source in sources:
                with pool._source_gate(source.thread_id):
                    ref = pool._begin_fork(source.thread_id)
                    row.update(create_intent=True, fork_ref=ref, fork_source=source.thread_id, create_at=time.time())
                    try:
                        save()
                    except BaseException:
                        row["create_intent"] = False
                        pool._finish_dispatch(ref)
                        raise
                    try:
                        result = self.asb.fork_thread(
                            source.thread_id, last_turn_id=source.first_turn_id, ephemeral=False, environments=envs
                        )
                        tid = _fork_identity(result, source.thread_id)
                        if not tid:
                            raise BridgeError(
                                "Unverified fork identity. Run dot_bridge env gc.", code="environment_unverified"
                            )
                    except BaseException as exc:
                        row["create_intent"] = not rejected_before_commit(exc)
                        pool._finish_dispatch(ref, uncertain=row["create_intent"])
                        raise
                    row["thread_id"] = tid
                    try:
                        save()
                    except ForkArchiving:
                        row.pop("thread_id")
                        row.update(create_intent=False)
                        pool._finish_dispatch(ref)
                        save()
                        continue
                    pool._finish_dispatch(ref, made=tid)
                    break
            else:
                raise ForkArchiving()
        attachment = _Attachment(self.home)
        row["environment_id"] = _check_attachment(row, self.backend, self.asb, attachment)
        save()
        return attachment

    def _wait(self, env, *, starting, cancel=None, patient=False):
        """`patient`: a fault of the moment does not end the wait, so that it does not cost a new machine."""
        from .cloud_env import PHASE_STOPPED

        end = time.monotonic() + (210 if starting else 90)
        if (deadline := current_deadline()) is not None:
            end = min(end, deadline)
        while time.monotonic() < end:
            if cancel and cancel.is_set():
                raise BridgeError(
                    "Environment startup cancelled. Check pending cleanup with dot_bridge env gc before starting again.",
                    code="cancelled",
                )
            try:
                status = self.service.status(env)
                if starting and status.get("failure") == "caas_session_limit_reached":
                    raise CloudEnvBusyError("Cloud session limit reached.")
                if not starting and status["phase"] == "deleted":
                    return status
                if starting and (status["phase"] in PHASE_STOPPED or status.get("failure")):
                    raise BridgeError(
                        "Environment terminated during startup. Check pending cleanup with dot_bridge env gc before starting again.",
                        code="cloud_env_expired",
                    )
                if starting and status["status"] == "connected" and status["phase"] == "running":
                    self.service.info(env)
                    return status
            except Exception as exc:
                from .compute_errors import Outcome, classify_failure

                if not (patient and momentary(exc)) and (
                    classify_failure(exc) != Outcome.TRANSIENT
                    or getattr(exc, "code", None) not in ("cloud_env_offline", "cloud_env_connecting", "timeout_error")
                ):
                    raise
            time.sleep(min(2, max(0, end - time.monotonic())))
        raise BridgeError("Environment transition unconfirmed. Run dot_bridge env gc.", code="timeout_error")

    def check_legacy_snapshot(self, held, cfg, root):
        """An older approval has no operation proof. Preserve its lease while allowing an explicit rebuild."""
        from .cloud_worker_env import ConfigService, _field, _identity_error, is_ready

        worker = held.get("worker")
        config_id = cfg.get("id")
        row = self.record(worker) or {}
        if (
            not row.get("closed")
            or row.get("discard_ack")
            or row.get("approval")
            or not row.get("environment_id")
            or not row.get("draft_id")
            or row.get("mode") != "draft"
            or row.get("state") != "cleanup_pending"
            or row.get("account") != root.name
            or row.get("environment_config_id") != config_id
            or not is_ready(cfg)
            or _field(cfg, "draft")
        ):
            return
        with self._operation(worker):
            slot = self._reservation(row)
            if not slot.owns(worker) or self.record(worker) != row:
                return
            request = {"environment_config_id": config_id, "draft_id": row["draft_id"]}
            res = ConfigService(self.asb)._call("READ_ONBOARDING", request)
            live = _field(res, "config") or {}
            draft = _field(live, "draft") or {}
            base = _field(draft, "base_version_id")
            if (
                _identity_error(live, config_id)
                or not base
                or base == _field(cfg, "version_id")
                or _field(live, "version_id") != _field(cfg, "version_id")
                or draft.get("id") != row["draft_id"]
                or _field(draft, "environment_id") not in (None, row["environment_id"])
            ):
                return
            status = self.service.status(row["environment_id"], timeout=10)
            if not status.get("phase") or not slot.owns(worker):
                return
            _record_phase(row, status["phase"])
            row.update(legacy_predecessor=True, cleanup_reason="legacy_closed")
            self._store(worker, row)

    def retiring(self, held, config_id, root):
        """Keep earlier receipts reserved while the service decides on a new snapshot."""
        rows = self._read_lease_map()
        for entry in (held, *held.get("retiring", [])):
            worker = entry.get("worker")
            row = self._validate_record(worker, rows[worker]) if worker in rows else {}
            if (
                not worker
                or worker != entry.get("session")
                or row.get("mode") != "draft"
                or row.get("state") != "cleanup_pending"
                or row.get("account") != root.name
                or row.get("environment_config_id") != config_id
                or not ((row.get("published") and row.get("approval")) or row.get("legacy_predecessor"))
                or not row.get("environment_id")
                or not row.get("draft_id")
            ):
                return False
        return True

    def _claim(self, pool, worker, row, root, candidates, configs=()):
        from .cloud_worker_env import draft_refusal

        # Inventory may need a network request. The atomic compute claim below
        # still arbitrates between simultaneous admissions, including other homes.
        from .compute_draft import undispatched

        if row["mode"] == "fork" and (busy := pool.managed_slot_busy()):
            from .slot_holders import reservation_text

            raise CloudEnvBusyError(
                "Managed fork slot busy. "
                + (
                    reservation_text(busy)
                    if not row.get("owner")
                    or (isinstance(busy.get("holder"), dict) and busy["holder"].get("kind") == "worker")
                    else "Check bridge_capabilities with slot_only=true."
                ),
                retry_after=busy["retry_after_s"],
            )
        if row["mode"] == "draft":
            for handle, prior in self.records().items():
                config = prior.get("environment_config_id")
                if (
                    handle != worker
                    and prior.get("owner")
                    and prior.get("account") == root.name
                    and config in candidates
                ):
                    from .reservations import recover_dead

                    if recover_dead(self, root, handle, lease=prior):
                        continue
                if (
                    handle == worker
                    or prior.get("account") != root.name
                    or config not in candidates
                    or not undispatched(prior)
                    or not ContainerLock.compute(root, config).owns(handle)
                ):
                    continue
                # A live creator holds the operation lock across claim and dispatch.
                try:
                    with self._operation(handle):
                        if self.record(handle) == prior:
                            self._stop(handle, prior)
                except (Timeout, BridgeError):
                    pass
        with self.lock:
            rows = {w: r for w, r in self.records().items() if not r.get("reservation_released")}
            if (alias := row.get("compute", {}).get("alias")) is not None:
                others = {handle: lease for handle, lease in rows.items() if handle != worker}
                if refusal := taken_name(self.home, alias, others):
                    raise refusal
            legacy = self.legacy_slot.holder()
            if any("account" not in r for r in rows.values()) or (
                legacy and (row["mode"] == "fork" or str(legacy.get("session", "")).startswith("env-"))
            ):
                from .slot_holders import profile_holder, reservation_facts, reservation_text

                label = profile_holder(self.home, legacy or {})
                info = dict(holder=label, **reservation_facts(self.home, self.legacy_slot, legacy or {}, label))
                raise CloudEnvBusyError("Check existing compute leases. " + reservation_text(info), retry_after=120)
            retry = None
            blocked = []
            for config in candidates:
                slot = ContainerLock.compute(root, config)
                held = slot.holder()
                previous = held if row.get("snapshot") and held and self.retiring(held, config, root) else None
                owner = next(
                    (
                        handle
                        for handle, r in rows.items()
                        if r["mode"] == row["mode"]
                        and r.get("environment_config_id") == config
                        and not (undispatched(r) and not slot.owns(handle))
                        and not (previous and slot.owns(handle))
                    ),
                    None,
                )
                if owner is not None:
                    if not configs:
                        blocked.append(held_slot(self.home, row, owner, rows[owner]))
                    continue
                # A crash on either side of acquire leaves a recoverable pre-create intent.
                row["environment_config_id"] = config
                self._store(worker, row)
                try:
                    held = slot.acquire(
                        client="env", session=worker, worker=worker, retiring=previous, profile_home=self.home
                    )
                    if "compute" in row:
                        row["compute"]["reservation"] = held
                        self._store(worker, row)
                except CloudEnvBusyError as exc:
                    self._store(worker, None)
                    retry = min(retry or 600, exc.retry_after or 120)
                    if not configs:
                        blocked.append(paused_slot(self.home, root, row, slot, exc))
                    continue
                return slot
            if "compute" in row:
                raise blocked[0]  # A compute lease names its one configuration.
            retry = retry or 120

            def until(config):
                reason = self._busy_until(config, rows, root, row.get("owner"))
                if reason and not row.get("owner"):
                    from .slot_holders import reservation_info, reservation_text

                    try:
                        info = reservation_info(self.home, root, config)
                    except BridgeError:
                        return reason
                    if info["holder"]["handle"]:
                        return reason + ". " + reservation_text(info)
                return reason

            if configs:
                text = draft_refusal(configs, self.home, retry, until)
            else:
                # A fork or a snapshot build has one slot. A session is not told whose lease holds it.
                local = row.get("owner") is None and "setup_owner" not in row
                text = " ".join(["Local compute reservations are busy.", *(map(str, blocked) if local else ())])
            raise CloudEnvBusyError(text, retry_after=retry)

    def _busy_until(self, config, rows, root, caller):
        """What holds this draft configuration, and who can end that. None if no local record does."""
        for handle, lease in rows.items():
            if lease.get("environment_config_id") != config:
                continue
            if "compute" in lease:
                verb = "reap" if lease.get("state") == "cleanup_pending" else "down"
                command = f", run dot_bridge compute {verb} {handle}" if caller is None else ""
                return f"until its compute lease ends{command}"
            if lease.get("state") == "cleanup_pending":
                return "until the cleanup of a stopped lease ends, run dot_bridge env gc"
            if lease.get("snapshot"):
                return "until its snapshot build ends"
            owner = lease.get("owner")
            if caller is not None and owner != caller:
                return "until another session stops its lease"
            if caller is not None:
                return f"until your lease ends, call env_stop with worker={handle}"
            if owner is not None:
                return (
                    "until the MCP session that owns its lease stops it, or after that session exited, "
                    f"run dot_bridge env stop --recover --worker {handle}"
                )
            return f"until its lease ends, run dot_bridge env stop --worker {handle}"
        slot = ContainerLock.compute(root, config)
        try:
            if slot.holder():
                return "until another profile releases it"
            left = slot.cooldown_left()
        except BridgeError:
            return "its reservation record is unreadable, run dot_bridge doctor"
        return f"cooling down for {math.ceil(left)} s" if left else None

    def _launch(self, pool, worker, row, root, cancel, config_name=None, on_compute_claim=None):
        from .asb import rejected_before_commit
        from .cloud_worker_env import CLEANUP_LOOKS_S, ConfigService, look_again

        draft = row["mode"] == "draft"
        rejected = set()
        if "compute" in row:
            free_ended(self, row["compute"]["publication"]["config"])
            look_again(self, row["compute"]["publication"]["config"], (0, *CLEANUP_LOOKS_S))
        while True:
            with draft_mutex(root) if draft else nullcontext():
                configs, candidates = [], [None]
                if "compute" in row:
                    candidates = [row["compute"]["publication"]["config"]]
                elif draft:
                    service = ConfigService(self.asb)
                    configs = service.list()
                    if config_name is not None:
                        configs = [cfg for cfg in configs if cfg.get("name") == config_name]
                    found = service.draft_candidates(self.home, configs, config_name)
                    candidates = [c for c in found if c not in rejected]
                slot = self._claim(pool, worker, row, root, candidates, configs)
                if configs:
                    name = next(cfg["name"] for cfg in configs if cfg.get("id") == row["environment_config_id"])
                    row["configuration"] = {"source": "owned:draft", "fallback": False, "name": name}
            try:
                if cancel and cancel.is_set():
                    raise BridgeError(
                        "Environment startup cancelled. Check pending cleanup with dot_bridge env gc before starting again.",
                        code="cancelled",
                    )
                from .compute_admission import authority_check

                if on_compute_claim:
                    on_compute_claim(worker)
                with authority_check(self, worker, row) if "compute" in row else nullcontext():
                    verified = self._create(pool, row, lambda: self._store(worker, row))
                return slot, verified
            except AsbRpcError as exc:
                conflict = (
                    draft
                    and exc.status_code == 409
                    and str(exc.rpc_code).upper() in ("10", "ABORTED")
                    and not exc.__cause__
                )
                if conflict or rejected_before_commit(exc):
                    row["create_intent"] = False
                    if "compute" in row:
                        row["compute"]["rejected"] = True
                        self._store(worker, row)
                if isinstance(exc, CloudEnvBusyError):
                    from .managed_usage import record_capacity

                    exc.retry_after = record_capacity(self.home, row["mode"], slot, exc)
                if not conflict or "compute" in row:
                    raise
                rejected.add(row["environment_config_id"])
                self._stop(worker, row)
                row.update(state="starting", create_intent=False)
                row.pop("environment_config_id", None)
                row.pop("configuration", None)

    def _ready_container(self, worker, row, slot, *, cancel=None, proxy=False):
        """Finish an identified allocation. No create request is sent here."""
        try:
            from .compute_admission import authority_check
            from .direct_tailnet import arrived, order

            patient = {"patient": True} if "compute" in row else {}
            # While the new container still starts, which then costs about 20 s instead of a minute.
            road = "direct_tailnet" in row.get("compute", {}) and order(self, worker, row)
            with authority_check(self, worker, row) if "compute" in row else nullcontext():
                status = self._wait(row["environment_id"], starting=True, cancel=cancel, **patient)
                if road:
                    arrived(self, worker, row)
                    status = self._wait(row["environment_id"], starting=True, cancel=cancel, **patient)
        except CloudEnvBusyError as exc:
            from .managed_usage import record_capacity

            exc.retry_after = record_capacity(self.home, row["mode"], slot, exc)
            raise
        if "compute" in row:
            from .compute_draft import access

            with authority_check(self, worker, row):
                row["compute"]["portal_host_key"] = steady(
                    "The first check of the machine", lambda: access(self, worker, row)
                )
        elif row["mode"] == "draft":
            from .found_container import mark

            mark(self.service, row["environment_id"], worker)
        if proxy:
            from .tailnet_worker import install_proxy

            install_proxy(self.service, row["environment_id"])
        slot.note_provisioned(row["created"])
        return status

    def _hold_owner(self, worker):
        # A dispatcher can deliver and close on different threads. OS exit releases the lock.
        guard = FileLock(str(self.path.parent / (worker + ".owner")), thread_local=False, timeout=0)
        try:
            guard.acquire()
        except Timeout as exc:
            raise BridgeError(
                "The owner lock is held. Use env_stop in the original session to stop this lease.", code="unknown_id"
            ) from exc
        self.owner_guard = guard

    def release_owner(self):
        if guard := getattr(self, "owner_guard", None):
            guard.release()

    def undo_adoption(self, worker, owner):
        """A failed delivery must not stop the existing environment."""
        try:
            with self._operation(worker):
                row = self.record(worker)
                if row and row.get("owner") == _sha(owner, 64) and row.get("state") == "running":
                    self._store(worker, {**row, "owner": self.previous_owner})
        finally:
            self.release_owner()

    def adopt(self, worker, owner):
        """Local stdio only. The CLI must opt in, or the previous stdio owner must have exited."""
        unavailable = "No matching running lease. Run dot_bridge env gc in the original profile."
        try:
            with self._operation(worker):
                row = self.record(worker)
                if not row or row.get("state") != "running" or not row.get("account") or not owner:
                    raise BridgeError(unavailable, code="unknown_id")
                if not row.get("transferable"):
                    action = (
                        "Use env_stop in the original session. "
                        f"After owner exit, run dot_bridge env stop --recover --worker {worker}."
                        if row.get("owner")
                        else f"Run dot_bridge env stop --worker {worker}. Then run dot_bridge env start --allow-adoption."
                    )
                    raise BridgeError(f"This lease does not allow adoption. {action}", code="unknown_id")
                self._hold_owner(worker)
                try:
                    target = self.target(worker, operation_locked=True)
                    status = self.service.status(target.env_id)
                    if status.get("phase") != "running" or status.get("status") != "connected" or status.get("failure"):
                        raise BridgeError(
                            f"The environment is unavailable. Run dot_bridge env stop --recover --worker {worker}."
                            if row.get("owner")
                            else f"The environment is unavailable. Run dot_bridge env stop --worker {worker}.",
                            code="environment_not_ready",
                        )
                    with self.lock:
                        if self.record(worker) != row or not self._reservation(row).owns(worker):
                            raise BridgeError(unavailable, code="unknown_id")
                        self.previous_owner = row.get("owner")
                        self._store(worker, {**row, "owner": _sha(owner, 64)})
                    return {
                        **status,
                        "worker": worker,
                        "adopted": True,
                        "lifecycle": lifecycle(row["created"], "running", row["mode"]),
                    }
                except BaseException:
                    self.release_owner()
                    raise
        except Timeout as exc:
            raise BridgeError(
                "A lease transition is in progress. Retry env_start with adopt_worker in five seconds.",
                code="cloud_env_busy",
                details={"retry_after_s": 5},
            ) from exc

    def start(
        self,
        *,
        draft=False,
        cancel=None,
        owner=None,
        proxy=False,
        transferable=False,
        compute_config=None,
        compute_request=None,
        config_name=None,
        on_compute_claim=None,
    ):
        from .worker_plane import WorkerPool

        if config_name is not None:
            from .cloud_worker_env import CONFIG_NAME, POOL_PREFIX, worker_config_name

            if not draft or not worker_config_name(config_name):
                raise ValidationError(
                    f"--config-name takes {CONFIG_NAME!r} or '{POOL_PREFIX} N', together with --draft."
                )
        if compute_config is not None:
            from .cloud_worker_env import require_compute_config

            # compute allocates only on its own configuration, never on the shared worker configuration.
            require_compute_config(compute_config)
        root = compute_root(self.home, self.asb)
        _ensure_private_dir(self.path.parent)
        worker = "env-" + secrets.token_hex(16)
        row = dict(
            mode="draft" if draft else "fork",
            created=time.time(),
            state="starting",
            account=root.name,
            owner=_sha(owner, 64) if owner is not None else None,
            create_intent=False,
        )
        if root.parent.parent.name == "members":
            row["member_digest"] = root.parent.name
        if compute_config is not None:
            from .cloud_worker_env import ConfigService
            from .compute_draft import SCHEMA, context, publication, require

            require(draft and owner is None and not proxy and not transferable, "Invalid compute draft launch.")
            service = ConfigService(self.asb)
            try:
                ident = steady("Looking for the configuration", lambda: service.named_id(compute_config))
                cfg = steady("Reading the configuration", lambda: service.read(ident))
                require(cfg.get("name") == compute_config, "Compute configuration name changed.")
                row["compute"] = {
                    "schema": SCHEMA,
                    "generation": worker,
                    "session_bound": bool((compute_request or {}).get("session_bound")),
                    "class": "dot_draft",
                    "context": context(self),
                    "publication": publication(self, ident, cfg),
                }
            except BridgeError as exc:
                # Configuration verification only reads the service. No draft request has been sent.
                if (
                    exc.code in ("auth_error", "reauth_required", "cloud_env_config_error", "environment_unverified")
                    or getattr(exc, "status_code", None) == 401
                ):
                    exc.before_dispatch = True
                raise
            if compute_request is not None:
                if "alias" in compute_request:
                    row["compute"]["alias"] = compute_request["alias"]
                if "machine_spec" in compute_request:
                    row["compute"]["machine_spec"] = compute_request["machine_spec"]
                if digest := compute_request.get("setup_digest"):
                    row["compute"]["setup_requests"] = {
                        digest: {"request_id": secrets.token_hex(16), "phase": "prepared"}
                    }
                if path := compute_request.get("tailscale_credential_file"):
                    row["compute"]["tailscale_credential_file"] = path
                if "keep" in compute_request:
                    row["compute"]["keep"] = compute_request["keep"]
                if "guest_options" in compute_request:
                    row["compute"]["guest_options"] = compute_request["guest_options"]
                if "group" in compute_request:
                    row["compute"]["group"] = compute_request["group"]
                if ident := compute_request.get("replacement_id"):
                    row["compute"]["replacement_id"] = ident
                if "fleet" in compute_request:
                    row["compute"]["fleet"] = compute_request["fleet"]
                if compute_request.get("direct_tailnet"):
                    row["compute"]["direct_tailnet"] = {}
                row["compute"].update(
                    ttl_seconds=compute_request["ttl_seconds"],
                    outputs=compute_request["outputs"],
                    route_requested=compute_request["route"],
                    admission="allocating",
                )
        # Short-lived CLI launches may have no running gateway. Check a
        # predecessor of this mode outside the draft and registry locks.
        for handle, previous in self.records().items() if compute_config is None else ():
            if previous.get("reservation_released"):
                continue
            if previous["mode"] != row["mode"] or previous.get("account") != root.name:
                continue
            if previous.get("state") == "running" and not previous.get("guarded"):
                continue
            try:
                self._recheck("lease", handle, previous)
            except (BridgeError, Timeout, OSError):
                pass
            break
        pool = WorkerPool(self.home, self.backend, self.asb, diagnostics_only=True, spares=0, fork_seed="off")
        try:
            named = {"config_name": config_name} if config_name else {}
            if on_compute_claim is not None:
                named["on_compute_claim"] = on_compute_claim
            with self._operation(worker):
                failure = None
                try:
                    slot, verified = self._launch(pool, worker, row, root, cancel, **named)
                    status = self._ready_container(worker, row, slot, cancel=cancel, proxy=proxy)
                    if owner is not None:
                        self._hold_owner(worker)
                        row["guarded"] = True
                    if transferable:
                        row["transferable"] = True
                    if self._stop_request(worker).exists():
                        raise BridgeError("The start was stopped by env stop.", code="cancelled")
                    row["state"] = "running"
                    if "compute" not in row:
                        from .managed_usage import clock

                        row.update(managed_started_at=clock(), managed_start_source="ready")
                    self._store(worker, row)
                    if verified:
                        verified.bind((worker, row, slot.holder()), None, created=True)
                    return {
                        **status,
                        "worker": worker,
                        "configuration": row.get("configuration", {"source": "owned:draft", "fallback": False}),
                        "lifecycle": lifecycle(row["created"], "running", row["mode"]),
                    }
                except BaseException as exc:
                    failure = exc
                    # Capture admission evidence before settlement edits the journal. An uncertain
                    # create keeps its intent even when the caller has received no handle.
                    if (
                        isinstance(exc, BridgeError)
                        and exc.code
                        in (
                            "cloud_env_busy",
                            "cloud_env_config_error",
                            "auth_error",
                            "reauth_required",
                            "worker_unavailable",
                        )
                        and not row.get("create_intent")
                        and not any(row.get(k) for k in ("draft_id", "thread_id", "environment_id"))
                    ):
                        exc.before_dispatch = True
                    self.release_owner()
                    # The start's own error wins; a failed cleanup is attached to it (details.cleanup).
                    self.settle(worker, row, failure)
                    raise
        finally:
            pool.close()

    def settle(self, worker, row, failure=None, run=None):
        """Stop a lease that an operation created, once it ends. A cleanup failure never replaces the
        operation's own error: it is attached to that error as details.cleanup, and the lease stays in
        cleanup_pending for env gc. Without an operation error the cleanup failure is raised."""
        try:
            stored = self.record(worker)
            if stored is None:
                return None
            if "compute" in row and failure is not None:
                from .compute_draft import DispatchAuthorityChanged

                if isinstance(failure, DispatchAuthorityChanged):
                    return None
                # Recover from the durable row only. A response write may have failed.
                row = stored
                row["state"] = "cleanup_pending"
                self._store(worker, row)
            if failure is not None:
                row["setup_error"] = getattr(failure, "code", type(failure).__name__)
                if "compute" in row:
                    self._store(worker, row)
            return self._stop(worker, row) if run is None else run(self._stop, worker, row)
        except Exception as exc:
            if failure is None:
                raise
            detail = {
                **(cleanup_report(row, home=self.home) if row.get("environment_id") else {}),
                **(
                    dict(
                        outcome="unknown",
                        recovery=_unknown_create_action(row, worker),
                        next_call=f"dot_bridge env gc --recheck {worker}",
                    )
                    if create_unknown(row)
                    else {}
                ),
                "worker": worker,
                "state": "cleanup_pending",
                "error_code": getattr(exc, "code", type(exc).__name__),
            }
            if isinstance(failure, BridgeError):
                failure.details = {**failure.details, "cleanup": detail}
            else:
                failure.add_note(cleanup_report(row, home=self.home)["recovery"])
                failure.details = {**getattr(failure, "details", {}), "cleanup": detail}
            return None

    def _discard(self, worker, row):
        from .cloud_worker_env import ConfigService, _field

        service = ConfigService(self.asb)
        if row.get("observed_draft") and "discard_revision" not in row:
            cfg = service.read(row["environment_config_id"])
            if self._draft_identity(cfg, row) != row["observed_draft"]:
                raise BridgeError("The draft changed. Check dot_bridge doctor.", code="environment_unverified")
            _check_attachment(row, self.backend, self.asb)
        if not row.get("draft_id") and row.get("environment_id"):
            # A config name or revision alone cannot identify our draft.
            cfg = service.read(row["environment_config_id"])
            draft = _field(cfg, "draft")
            if (
                cfg.get("id") == row["environment_config_id"]
                and _field(cfg, "is_owner") is True
                and isinstance(draft, dict)
                and _environment_id(draft) == row["environment_id"]
            ):
                row["draft_id"] = _field(draft, "draft_id") or draft.get("id")
                self._store(worker, row)
        request = {k: row.get(k) for k in ("environment_config_id", "draft_id")}
        if not all(isinstance(v, str) and v.strip() for v in request.values()):
            raise BridgeError("Incomplete draft receipt.", code="environment_unverified")
        try:
            response = service._call("READ_ONBOARDING", request)
        except AsbRpcError as exc:
            # Only typed absence on the exact, previously journaled draft can
            # replace an acknowledgement. _stop still verifies the environment.
            from .compute_draft import CONFIGURATION_DELETED, absent, deleted_text, surviving_configuration

            if not absent(exc):
                raise
            if "discard_revision" in row:
                return
            if surviving_configuration(service, request["environment_config_id"]) is not None:
                raise
            # Nothing is left to discard. From now on only the machine itself is watched.
            row.update(discard_ack=True, cleanup_reason=CONFIGURATION_DELETED)
            self._store(worker, row)
            raise BridgeError(deleted_text(), code="cleanup_pending") from exc
        if row.get("snapshot"):
            from .cloud_worker_env import _check_onboarding, _check_thread

            _check_onboarding(row, response)
            _check_thread(self.asb, row, before_approval=True)
        for key in (*request, "environment_id"):
            value = _field(response, key)
            if value is not None and row.get(key) not in (None, value):
                raise BridgeError("Draft target changed.", code="environment_unverified")
        if not row.get("environment_id") and _field(response, "environment_id"):
            row["environment_id"] = _environment_id(response)
            _check_attachment(row, self.backend, self.asb)
            self._store(worker, row)
        config = _field(response, "config") or {}
        draft = _field(config, "draft") or {}
        if (
            not isinstance(config, dict)
            or not isinstance(draft, dict)
            or config.get("id", request["environment_config_id"]) != request["environment_config_id"]
            or _field(config, "is_owner") is False
            or _field(config, "environment_id") not in (None, row.get("environment_id"))
            or draft.get("id", request["draft_id"]) != request["draft_id"]
            or _field(draft, "draft_id") not in (None, request["draft_id"])
            or (row.get("environment_id") and _field(draft, "environment_id") not in (None, row["environment_id"]))
        ):
            raise BridgeError("Draft identity changed.", code="environment_unverified")
        if not row.get("environment_id"):
            row["environment_id"] = _environment_id(draft)
            _check_attachment(row, self.backend, self.asb)
        revision = _field(draft, "revision")
        if isinstance(revision, str) and re.fullmatch("[0-9]{1,20}", revision):
            revision = int(revision)
        if type(revision) is not int or revision < 0:
            raise BridgeError("Cannot verify draft revision.", code="environment_unverified")
        observed = row.get("observed_draft", {}).get("revision")
        if observed is not None and str(observed) != str(revision):
            raise BridgeError("The observed draft changed. Check dot_bridge doctor.", code="environment_unverified")
        if row.get("discard_revision", revision) != revision:
            raise BridgeError("Draft revision changed.", code="environment_unverified")
        from .found_container import confirm

        confirm(self, worker, row)
        row["discard_revision"] = revision
        self._store(worker, row)
        try:
            service._call("DISCARD_ONBOARDING", {**request, "expected_revision": revision})
        except AsbRpcError as exc:
            if str(exc.rpc_code).upper() in ("9", "FAILED_PRECONDITION"):
                row["cleanup_reason"] = "non_editable"
                self._store(worker, row)
                if row.get("environment_id"):
                    self._observe_cleanup(worker, row)
            raise

    @staticmethod
    def _draft_identity(cfg, row):
        from .cloud_worker_env import SHARE_PRIVATE, _field

        draft = cfg.get("draft")
        if (
            cfg.get("id") != row["environment_config_id"]
            or _field(cfg, "is_owner") is not True
            or _field(cfg, "share_settings") != SHARE_PRIVATE
            or not isinstance(draft, dict)
            or _field(draft, "is_owner") is False
        ):
            return None
        ident = _field(draft, "draft_id") or draft.get("id")
        if not isinstance(ident, str) or not ident.strip() or ident.strip() != ident or draft.get("id", ident) != ident:
            return None
        return {"draft_id": ident, "environment_id": _environment_id(draft), "revision": _field(draft, "revision")}

    def _observe_lost_create(self, service, row, save, *, ended=True):
        # Pin a candidate while we still hold the configuration slot. A later GC must never guess
        # based only on the config name or adopt a replacement draft.
        if ended:
            row["create_ended_at"] = time.time()
        try:
            save()
            if "compute" in row:
                return  # Only a draft whose own time lies within this request counts (_reconcile_draft).
            observed = self._draft_identity(service.read(row["environment_config_id"]), row)
            if observed:
                row["observed_draft"] = observed
                save()
        except Exception:
            # A failed secondary lookup cannot replace the original create failure.
            return

    @staticmethod
    def _made_by_this_request(cfg, row, candidate, started):
        """The draft that was seen right after the request, or one whose own time lies within the request."""
        from .cloud_worker_env import _field
        from .fork_ledger import epoch_of
        from .runtime_env import CLOCK_SKEW_MIN_SECONDS, server_clock_offset

        if observed := row.get("observed_draft"):
            return observed == candidate
        created = epoch_of(_field(cfg["draft"], "created_at"))
        # The end is missing if the server closed or was killed during the request.
        latest = started + DRAFT_SETTLE_S
        ended = epoch_of(row.get("create_ended_at", latest))
        if created is None or ended is None or ended > latest:
            return False
        # The service has its own clock, and a smaller difference than this is not measured.
        slack = 2 * CLOCK_SKEW_MIN_SECONDS
        return started - slack <= created - server_clock_offset() <= ended + slack

    def _reconcile_draft(self, worker, row):
        """After the grace period give up the start, or recover the exact draft observed during creation.

        A configuration without a draft is no proof that no machine exists: it names none for a running one either.
        Nothing finds such a machine, so holding the reservation for it would help nobody (compute_draft.unseen_until).
        A container that is there is looked into first. The time alone never ends one (found_container)."""
        from .cloud_worker_env import ConfigService, _field

        if row["mode"] != "draft" or any(row.get(k) for k in ("draft_id", "thread_id", "environment_id")):
            return False
        started = row.get("create_at", row["created"])
        if type(started) not in (int, float) or not math.isfinite(started) or started <= 0:
            return False
        if time.time() - started < DRAFT_SETTLE_S:
            return False
        config_id = row.get("environment_config_id")
        if not isinstance(config_id, str) or not config_id.strip():
            return False
        cfg = ConfigService(self.asb).read(config_id)
        if cfg.get("id") != config_id or _field(cfg, "is_owner") is not True:
            return False
        known = _verified_computers(self.backend)
        if _field(cfg, "draft") is None:
            return True
        candidate = self._draft_identity(cfg, row)
        if not candidate or candidate["environment_id"] in known:
            return False
        from .found_container import ENDED, GONE, MINE, OTHER, OURS, UNPROVEN, examine, take_over

        found = examine(self, worker, row, candidate["environment_id"]) if candidate["environment_id"] else None
        if found in (OTHER, GONE):
            # Nothing that the configuration shows is ours. A second container of this start would end by itself.
            return True
        if found not in MINE:
            return False
        if found != OURS and not self._made_by_this_request(cfg, row, candidate, started):
            if found == ENDED:
                return True
            row["create_look"]["found"] = UNPROVEN
            self._store(worker, row)
            return False
        # Use the normal revision-checked discard and verified stop path. Keep this evidence on retry.
        take_over(row, candidate)
        self._store(worker, row)
        return False

    def pending_status(self, worker, *, owner=None):
        """Observe a pending target without constructing an executable Target."""
        if not isinstance(worker, str) or not _HANDLE.fullmatch(worker):
            return None
        if (self.record(worker) or {}).get("state") not in ("cleanup_pending", "unverified_stopped"):
            return None
        try:
            with self._operation(worker):
                return self._pending_observation(worker, owner)
        except Timeout as exc:
            raise BridgeError("Cleanup is in progress. Retry environment status.", code="cleanup_pending") from exc

    def _pending_observation(self, worker, owner):
        row = self.record(worker)
        if not row or row.get("state") not in ("cleanup_pending", "unverified_stopped"):
            return None
        if owner is not None and row.get("owner") != _sha(owner, 64):
            raise BridgeError("No lease in this session. Use the original session.", code="unknown_id")
        if "compute" in row:
            from .compute_draft import retirement_proof

            _, status = retirement_proof(self, worker, row)
            report = cleanup_report({**row, "last_phase": status["phase"]}, worker, home=self.home)
            return {**report, "status": "cleanup_pending", "connection": status.get("status"), "observation": "current"}
        if row.get("reservation_released"):
            return dict(status="unverified_stopped", **cleanup_report(row, worker, home=self.home))
        if row.get("release_pending"):
            return dict(status="cleanup_pending", **cleanup_report(row, worker, home=self.home))
        if not self._reservation(row).owns(worker):
            raise BridgeError("Lease ownership changed. Run dot_bridge env gc.", code="environment_unverified")
        try:
            status = self._observe_cleanup(worker, row) if row.get("environment_id") else {}
        except (BridgeError, OSError):
            return {
                "status": "cleanup_pending",
                "connection": "unknown",
                **cleanup_report({**row, "observation_failed": True}, worker, home=self.home),
            }
        row.pop("observation_failed", None)
        return {
            "status": "cleanup_pending",
            "connection": status.get("status", "unknown"),
            **cleanup_report(row, worker, home=self.home),
            "observation": "current" if status.get("phase") else "unknown",
        }

    def _observe_cleanup(self, worker, row, *, expected=None):
        row["next_check"] = time.time() + RECHECK_S
        try:
            from .cloud_worker_env import _remaining

            status = self.service.status(row["environment_id"], timeout=_remaining(10))
            if not status.get("phase"):
                raise BridgeError(
                    "Cannot verify cleanup phase. Run dot_bridge env gc to recheck pending cleanup.",
                    code="cleanup_pending",
                )
            _record_phase(row, status["phase"])
            row.pop("observation_failed", None)
            return status
        except (BridgeError, OSError):
            row["observation_failed"] = True
            raise
        finally:
            with self.lock:
                if expected is not None and self.record(worker) != expected:
                    raise BridgeError("Cleanup generation changed.", code="environment_unverified")
                self._store(worker, row)

    def _recover_onboarding_thread(self, worker, row):
        """A legacy close can lack the original thread. Never substitute a new fork."""
        from .cloud_worker_env import SHARE_PRIVATE, ConfigService, _field

        if (
            row["mode"] != "draft"
            or not row.get("closed")
            or row.get("discard_revision") is not None
            or not row.get("draft_id")
            or not row.get("account")
            or row.get("thread_checked")
        ):
            return
        request = {k: row[k] for k in ("environment_config_id", "draft_id")}
        reply = ConfigService(self.asb)._call("READ_ONBOARDING", request, timeout=10)
        cfg = _field(reply, "config") or {}
        draft = _field(cfg, "draft") or {}
        tid = _field(cfg, "thread_id")
        if (
            cfg.get("id") != request["environment_config_id"]
            or _field(cfg, "is_owner") is not True
            or _field(cfg, "share_settings") != SHARE_PRIVATE
            or draft.get("id") != request["draft_id"]
            or _field(cfg, "environment_id") != row["environment_id"]
        ):
            return
        if not tid:
            row["thread_checked"] = True
            self._store(worker, row)
            return
        if not isinstance(tid, str) or tid.strip() != tid:
            return
        thread = self.asb.read_thread(tid)
        if (
            (thread.get("thread") or {}).get("id") != tid
            or managed_environment_id(self.asb, self.backend, tid) != row["environment_id"]
            or not self._reservation(row).owns(worker)
        ):
            return
        row.update(onboarding_thread=tid, thread_checked=True, legacy_onboarding=True)
        if thread.get("archived") is True:
            row["onboarding_archived"] = True
        self._store(worker, row)

    @staticmethod
    def _bound_onboarding(row):
        return not row.get("identity_conflict") and row.get("onboarding_binding") == dict(
            environment_config_id=row.get("environment_config_id"),
            draft_id=row.get("draft_id"),
            environment_id=row.get("environment_id"),
            thread_id=row.get("onboarding_thread"),
        )

    def _archive_onboarding(self, worker, row):
        """Archive only the thread returned by this exact onboarding creation."""
        tid = row.get("onboarding_thread")
        if not tid or row.get("onboarding_archived"):
            return
        if not (row.get("snapshot") or row.get("legacy_onboarding")) or not self._reservation(row).owns(worker):
            raise BridgeError("Snapshot ownership changed. Run dot_bridge env gc.", code="cleanup_pending")
        row["cleanup_reason"] = "archive_unconfirmed"

        from .cloud_worker_env import _check_thread

        if not _check_thread(self.asb, row):
            if row.get("snapshot") and not self._bound_onboarding(row):
                row["identity_conflict"] = True
                raise BridgeError(
                    "Missing onboarding proof. Ask cloud support to check the draft.", code="environment_unverified"
                )
            row["archive_sent"] = True
            self._store(worker, row)
            self.asb.archive_thread(tid)
            if not _check_thread(self.asb, row):
                raise BridgeError("Onboarding archive is unconfirmed. Run dot_bridge env gc.", code="cleanup_pending")
        row.update(onboarding_archived=True, cleanup_reason="deleting")
        self._store(worker, row)

    def _finish_onboarding(self, worker, row, status):
        """Complete once after durable publication. Poll only the first confirmed archive."""
        from .cloud_worker_env import ConfigService, _check_thread, _field

        if not row.get("onboarding_thread") or row.get("onboarding_archived"):
            return status
        if (
            row.get("approval")
            and not row.get("published")
            and not row.get("approval_failed")
            and status.get("phase") != "deleted"
        ):
            return status
        if not (row.get("snapshot") or row.get("legacy_onboarding")) or not self._reservation(row).owns(worker):
            raise BridgeError("Snapshot ownership changed. Run dot_bridge env gc.", code="cleanup_pending")
        if row.get("snapshot") and not self._bound_onboarding(row):
            row["identity_conflict"] = True
            raise BridgeError(
                "Missing onboarding proof. Ask cloud support to check the draft.", code="environment_unverified"
            )
        if row.get("published") and status.get("phase") != "deleted" and not row.get("completion_sent"):
            if not row.get("approval_operation") or not row.get("draft_id"):
                row["cleanup_reason"] = "missing_approval_receipt"
                self._store(worker, row)
                return status
            if _check_thread(self.asb, row):
                row["identity_conflict"] = True
                raise BridgeError(
                    "The thread closed before completion. Ask cloud support to check the draft.",
                    code="environment_unverified",
                )
            request = dict(
                environment_config_id=row["environment_config_id"],
                draft_id=row["draft_id"],
                operation_id=row["approval_operation"],
                thread_id=row["onboarding_thread"],
                continue_draft=False,
            )
            row["completion_sent"] = True
            self._store(worker, row)
            try:
                reply = ConfigService(self.asb)._call("COMPLETE_ONBOARDING_APPROVAL", request, timeout=30)
                cfg = _field(reply, "config") or {}
                if (
                    cfg.get("id") == row["environment_config_id"]
                    and _field(cfg, "is_owner") is True
                    and all(_field(cfg, k) in (None, v) for k, v in row["onboarding_binding"].items())
                ):
                    row["completion_ack"] = True
                else:
                    row["identity_conflict"] = True
                    row["completion_error"] = "environment_unverified"
            except (BridgeError, OSError) as exc:
                row["completion_error"] = getattr(exc, "code", "environment_unverified")
            self._store(worker, row)
        self._archive_onboarding(worker, row)
        if status.get("phase") == "deleted":
            return status
        end = time.monotonic() + ONBOARDING_DELETE_WAIT_S
        if (deadline := current_deadline()) is not None:
            end = min(end, deadline)
        while True:
            status = self._observe_cleanup(worker, row)
            if status.get("phase") == "deleted" or time.monotonic() >= end:
                return status
            time.sleep(min(3, max(0, end - time.monotonic())))

    def _stop(self, worker, row, *, recheck=False):
        from .errors import ThreadNotFoundError

        if "compute" in row:
            from .compute_draft import stop

            return stop(self, worker, row)
        if row.get("reservation_released"):
            return cleanup_report(row, worker, home=self.home)
        if row.get("release_pending"):
            return self._resume_release(worker, row)
        row["state"] = "cleanup_pending"
        row.setdefault("cleanup_since", time.time())
        # Some older intent records lack both timestamps. Persist the first
        # observation once so a later GC can honor the full grace period.
        row.setdefault("created", time.time())
        try:
            self._store(worker, row)
            slot = self._reservation(row)
            if slot.released(worker, worker):
                self._remove_released(slot, worker)
                return {"worker": worker, "lifecycle": lifecycle(row["created"], "released", row["mode"])}
            provisioned = row.get("create_intent", True) or any(
                row.get(k) for k in ("draft_id", "thread_id", "environment_id")
            )
            if provisioned and row["mode"] == "fork" and not row.get("thread_id") and row.get("fork_ref"):
                from .worker_plane import WorkerPool

                pool = WorkerPool(self.home, self.backend, self.asb, diagnostics_only=True, spares=0, fork_seed="off")
                try:
                    ref = row["fork_ref"]
                    if pool.reconcile_forks([ref])[ref] == "not_needed":
                        row["create_intent"] = provisioned = False
                        self._store(worker, row)
                finally:
                    pool.close()
            if not slot.owns(worker):
                if not provisioned:
                    # Nothing was created and the reservation is not ours (any more): only the row is left.
                    self._store(worker, None)
                    return {"worker": worker, "lifecycle": lifecycle(row["created"], "released", row["mode"])}
                raise BridgeError(
                    "Lease owner unverified. Check the lease in its original profile before retrying cleanup.",
                    code="cleanup_pending",
                )
            if row.get("identity_conflict"):
                raise BridgeError(
                    "Onboarding identities conflict. Ask cloud support to check the draft.",
                    code="environment_unverified",
                )
            status = {}
            # A prior acknowledgement, including legacy "closed", never proves deletion.
            if provisioned and (
                row.get("closed")
                or row.get("discard_ack")
                or row.get("onboarding_archived")
                or row.get("approval")
                or row.get("cleanup_reason") == "non_editable"
            ):
                if row.get("approval") and not row.get("onboarding_archived"):
                    row["cleanup_reason"] = "approved" if row.get("published") else "approval_unknown"
                elif (
                    row.get("closed")
                    and row["mode"] == "draft"
                    and not row.get("discard_ack")
                    and not row.get("onboarding_archived")
                ):
                    row["cleanup_reason"] = "legacy_closed"
                if not row.get("environment_id"):
                    raise BridgeError("No termination receipt. Run dot_bridge env gc.", code="cleanup_pending")
                status = self._observe_cleanup(worker, row)
                if self._stopped_expired(row):
                    return self._settle_stopped(worker, row)
                if row["last_phase"] != "deleted" and not row.get("onboarding_thread"):
                    if recheck:
                        row.pop("thread_checked", None)
                    self._recover_onboarding_thread(worker, row)
                if row.get("approval") and not row.get("published") and not row.get("approval_failed"):
                    # Deletion proves compute termination only. Approval can still need its original lease.
                    raise BridgeError(cleanup_report(row, home=self.home)["recovery"], code="cleanup_pending")
                if row.get("onboarding_thread") and row.get("cleanup_reason") != "non_editable":
                    status = self._finish_onboarding(worker, row, status)
                if row["last_phase"] != "deleted":
                    if row.get("onboarding_archived"):
                        if row.get("checked_archive"):
                            row["cleanup_reason"] = "deletion_unconfirmed"
                        row["checked_archive"] = True
                        self._store(worker, row)
                    raise BridgeError(cleanup_report(row, home=self.home)["recovery"], code="cleanup_pending")
            elif provisioned:
                if row["mode"] == "draft":
                    if row.get("onboarding_thread"):
                        self._discard(worker, row)
                        row["discard_ack"] = True
                        self._store(worker, row)
                        self._archive_onboarding(worker, row)
                    elif row.get("draft_id") or row.get("environment_id"):
                        self._discard(worker, row)
                    elif self._reconcile_draft(worker, row):
                        row["create_intent"] = provisioned = False
                    elif row.get("draft_id") and row.get("environment_id"):
                        self._discard(worker, row)
                    else:
                        raise BridgeError(
                            "The draft has no verified receipt. Retry dot_bridge env gc after the grace period.",
                            code="cleanup_pending",
                        )
                else:
                    if not row.get("thread_id"):
                        raise BridgeError("Unknown fork receipt.", code="environment_unverified")
                    if not row.get("environment_id"):
                        row["environment_id"] = managed_environment_id(self.asb, self.backend, row["thread_id"])
                        self._store(worker, row)
                    try:
                        self.asb.archive_thread(row["thread_id"])
                    except ThreadNotFoundError:
                        pass
                if row["mode"] == "draft":
                    row["discard_ack"] = True
                else:
                    row["archive_ack"] = True
                    row["closed"] = True  # Preserve the fork archive receipt for legacy readers.
                self._store(worker, row)
            if provisioned and not status:
                if not row.get("environment_id"):
                    raise BridgeError("Missing termination target.", code="environment_unverified")
                status = self._wait(row["environment_id"], starting=False)
            # The guest has stopped. A slow or failed local retirement must not extend its interval.
            if row.get("managed_started_at") is not None and row.get("managed_ended_at") is None:
                from .managed_usage import clock

                row["managed_ended_at"] = clock()
                self._store(worker, row)
            with self.lock:
                if slot.release(session=worker, worker=worker, stopped=True, provisioned=provisioned) != "released":
                    raise BridgeError(
                        "Slot release unconfirmed. Run dot_bridge env gc to recheck pending cleanup.",
                        code="cleanup_pending",
                    )
                self._remove_released(slot, worker)
        except Exception as exc:
            if row.get("identity_conflict") or row.get("account_changed"):
                self._store(worker, row)
            report = cleanup_report(row, worker, home=self.home)
            raise BridgeError(
                report["recovery"],
                code="cleanup_pending",
                details={"worker": worker, "cleanup": report, **self._setup_error(row)},
            ) from exc
        return {**status, "worker": worker, "lifecycle": lifecycle(row["created"], "released", row["mode"])}

    def released_status(self, worker, *, owner=None, include_profile=False):
        if not isinstance(worker, str) or not _HANDLE.fullmatch(worker) or self.record(worker) is not None:
            return None
        try:
            receipt = json.loads(read_shared(self.path.parent / "released" / worker))
        except FileNotFoundError:
            return None
        if owner is not None and receipt["owner"] != _sha(owner, 64):
            template = receipt.get("replacement_template") or {}
            if not (include_profile and receipt["owner"] is None and template.get("session_bound") is False):
                return None
        # `compute status` and `compute down` of an ended handle read the machine themselves (compute_revive).
        return {k: v for k, v in receipt.items() if k not in ("owner", "machine")}

    def _remove_released(self, slot, worker, *, confirmed_compute=False):
        row = self.record(worker)
        member = (row or {}).get("compute") or {}
        # A draft that the service still shows after its end, and until when a machine can run that nobody finds.
        left = {key: member[key] for key in ("draft_listed", "unseen_until") if member.get(key)}
        if confirmed_compute and not member.get("fleet"):
            from .compute_session import alias_of

            template = {"alias": alias_of(member), "session_bound": member.get("session_bound") is not False}
            if "guest_options" in member:
                options = member["guest_options"]
                kept = ("net", "size", "ram_percent", "via", "fallback")  # The way and its ban, too.
                template["guest_options"] = {k: options[k] for k in kept if k in options}
            left["replacement_template"] = template
        if receipt := member.get("replacement_retire") or (member.get("replacement_old") or {}).get("id"):
            left["replacement_retire"] = receipt
        if member.get("replacement_id") and member.get("fleet") == member["replacement_id"]:
            left["replacement_id"] = member["replacement_id"]
        from . import compute_revive

        if known := compute_revive.identities(row or {}):
            left["machine"] = known
        if row and row["mode"] == "draft" and (row.get("owner") or left):
            from .sessions import _atomic_write_json

            directory = self.path.parent / "released"
            make_directory(directory, exist_ok=True)
            owner = row.get("owner")
            if confirmed_compute and not owner and worker in self.compute_release_owners:
                owner = _sha(self.compute_release_owners[worker], 64)
            _atomic_write_json(
                directory / worker,
                {
                    "worker": worker,
                    "owner": owner,
                    **left,
                    "status": "released",
                    "phase": "deleted",
                    "released_at": time.time(),
                    "by": row.get("release_source", "env_stop"),
                    "lifecycle": lifecycle(row["created"], "released", row["mode"]),
                },
            )
            if known:
                # The slot is released. Keep the retryable row until the timer can find its checks.
                compute_revive.arm(self, worker)
        self._store(worker, None)
        try:
            slot.settled(worker)
        except (Timeout, BridgeError, OSError):
            # Both authoritative records are gone. A redundant recovery receipt cannot reopen the lease.
            pass

    @staticmethod
    def _setup_error(row):
        return {"setup_error": row["setup_error"]} if row.get("setup_error") else {}

    def _recover_owner(self, worker, row):
        if not (
            row
            and row.get("owner")
            and row.get("account")
            and row.get("state") == "running"
            and (row.get("guarded") or row.get("transferable"))
        ):
            raise BridgeError(
                "Missing MCP owner proof. Use the original session or ask cloud support to verify termination.",
                code="unknown_id",
            )
        self._hold_owner(worker)
        try:
            if not self._reservation(row).owns(worker) or self.record(worker) != row:
                raise BridgeError("Lease ownership changed. Check dot_bridge env gc.", code="environment_unverified")
            status = self.service.status(row["environment_id"])
            if status.get("phase") == "deleted":
                row["closed"] = True
            elif status.get("phase") == "running" and status.get("status") == "connected" and not status.get("failure"):
                self.target(worker, operation_locked=True)
                if row["mode"] == "draft":
                    from .cloud_worker_env import SHARE_PRIVATE, ConfigService, _field

                    reply = ConfigService(self.asb)._call(
                        "READ_ONBOARDING", {key: row[key] for key in ("environment_config_id", "draft_id")}
                    )
                    cfg = _field(reply, "config") or {}
                    draft = _field(cfg, "draft") or {}
                    if (
                        cfg.get("id") != row["environment_config_id"]
                        or _field(cfg, "is_owner") is not True
                        or _field(cfg, "share_settings") != SHARE_PRIVATE
                        or draft.get("id") != row["draft_id"]
                        or (_field(cfg, "environment_id") or _field(draft, "environment_id")) != row["environment_id"]
                    ):
                        raise BridgeError(
                            "Draft ownership changed. Ask cloud support to verify termination.",
                            code="environment_unverified",
                        )
            else:
                raise BridgeError(
                    f"Cannot verify the environment state. Check dot_bridge env status --worker {worker}.",
                    code="environment_unverified",
                )
            return self._stop(worker, row)
        finally:
            self.release_owner()

    def stop(self, worker, *, owner=None, pending_only=False, setup_owner=None, recover=False, session_close=False):
        lock = self._operation(worker)
        lock.timeout = STOP_WAIT_S["close" if session_close else "stop"]
        try:
            with lock:
                row = self.record(worker)
                if recover and owner is None and not pending_only:
                    if row is None and (released := self.released_status(worker)):
                        return released
                    if row and "compute" in row and row.get("state") == "running":
                        from .compute_writers import activity

                        with activity(self, worker, "inspection"):
                            return self._recover_owner(worker, self.record(worker))
                    return self._recover_owner(worker, row)
                own = row and row.get("owner") == (_sha(owner, 64) if owner is not None else None)
                if pending_only and row:
                    if row.get("setup_owner"):
                        own = setup_owner is not None and row["setup_owner"] == _sha(setup_owner, 64)
                    own = own and row.get("state") == "cleanup_pending"
                if not own:
                    raise BridgeError(
                        "No matching lease here. For MCP handles, call env_stop in the original session. "
                        f"After owner exit, run dot_bridge env stop --recover --worker {worker}.",
                        code="unknown_id",
                    )
                with ExitStack() as until_end:
                    if "compute" in row and row.get("state") == "running":
                        from .compute_writers import activity

                        # No writer starts from here on. A stop that fails before its commit leaves the lease running.
                        until_end.enter_context(activity(self, worker, "inspection"))
                        row = self.record(worker)
                    if session_close and owner is not None:
                        row["release_source"] = "mcp-session-close"
                    return {**self._stop(worker, row), **self._setup_error(row)}
        except Timeout as exc:
            if recover or pending_only or not self._ask_stop(worker, owner):
                text = "Environment transition in progress. Retry environment status."
            else:
                text = "Another operation holds this lease. The stop is stored. dot_bridge env gc or a gateway ends it."
            raise BridgeError(text, code="cleanup_pending") from exc

    def _check_lease(self, worker, expected, *, force=False, wait=0):
        """Probe one generation. A running orphan is never stopped by the probe."""
        from .compute_draft import operation, service_time
        from .compute_lifecycle import CHECK_WORK

        compute = "compute" in expected
        if compute and not force and newer_looks_after(self, worker):
            return False
        with operation(self, worker, wait, CHECK_WORK) if compute else self._operation(worker):
            row = self.record(worker)
            # A compute lease is checked as it is stored now: logins store proofs all the time. Its generation is
            # its handle. Other leases are probed only as they were sampled.
            if not row or (row != expected and not compute):
                return False
            if self._leaving(worker, row):
                self._stop(worker, row)
                return True
            if row.get("state") == "running" and quiet_deadline(row.get("compute") or {}) > service_time():
                return False
            if "compute" in row:
                from .compute_draft import (
                    has_ended,
                    retire_ended,
                    retirement_proof,
                    confirmed_expiry,
                    settle_lost_create,
                    undispatched,
                )

                settle_lost_create(self, worker, row)
                if undispatched(row):
                    self._stop(worker, row)
                    return True
                from .compute_admission import FAILURES, AdmissionEvidence, record_failure

                member = row["compute"]
                clocked_guest = row.get("state") == "running" and "guest_options" in member and member.get("grant")
                deadline_failure = None
                if clocked_guest and not member.get("replaced"):
                    from .compute_lifecycle import guest_deadline, renewal_due, warn_guest

                    if renewal_due(row, member["grant"], time.time(), 0, self.home):
                        try:
                            renewed = guest_deadline(self, worker, row, member["grant"], time.time)
                            AdmissionEvidence.partial(member, renewed).apply(self, worker, row, renew_grant=True)
                        except FAILURES as exc:
                            if getattr(exc, "admission_recorded_for", None) != worker:
                                record_failure(self, worker, row, exc)
                            from .compute_admission import unavailable

                            if unavailable(exc):
                                raise
                            deadline_failure = exc
                    else:
                        warn_guest(self, worker, row, member["grant"], time.time)
                _, status = retirement_proof(self, worker, row)
                if row.get("state") != "running" or has_ended(self, worker, row, status.get("phase")):
                    if row.get("state") == "running":
                        retire_ended(self, worker, row)
                    self._stop(worker, row)
                    return True
                if status.get("phase") in PHASE_STOPPED:
                    from .compute_lifecycle import busy_tick

                    busy_tick(self, worker, row)
                    return False  # The platform may start it again. There is nothing to check until then.
                if deadline_failure is not None:
                    raise deadline_failure
                member = row["compute"]
                if "admission" in member and not member.get("checkpoint_required"):
                    from .compute_lifecycle import grant_deadline

                    try:
                        grant = grant_deadline(self, row)
                        if "guest_options" in member:
                            from .compute_lifecycle import guest_deadline

                            grant = guest_deadline(self, worker, row, grant, time.time)
                    except FAILURES as exc:
                        record_failure(self, worker, row, exc)
                        raise
                    AdmissionEvidence.partial(member, grant).apply(self, worker, row, renew_grant=True)
                    if confirmed_expiry(row, grant):
                        retire_ended(self, worker, row)
                        self._stop(worker, row)
                        return True
                if member.get("checkpoint_required"):
                    from .compute_lifecycle import maintain

                    return maintain(self, worker, row)
                return False
            if row.get("reservation_released"):
                return False
            if row.get("release_pending"):
                self._resume_release(worker, row)
                return True
            running = row.get("state") == "running"
            if not force and not running:
                due = row.get("next_check")
                if type(due) in (int, float) and 0 < due - time.time() <= RECHECK_S:
                    return False
            slot = self._reservation(row)
            if (
                not running
                and row.get("create_intent") is False
                and not any(row.get(k) for k in ("draft_id", "thread_id", "environment_id", "approval"))
            ):
                if not force and (_age(row.get("created")) or 0) < ORPHAN_GRACE_S:
                    return False
                self._stop(worker, row)
                return True
            if slot.released(worker, worker):
                self._remove_released(slot, worker)
                return True
            held = slot.holder()
            if not held or not slot.owns(worker) or not row.get("account") or row.get("identity_conflict"):
                return False
            # A different Environments object holds the dispatcher guard. Never
            # overwrite its owner_guard, even when running in the same process.
            with FileLock(str(self.path.parent / (worker + ".owner")), timeout=0):
                if not row.get("environment_id"):
                    if not running and row.get("mode") == "draft" and self._reconcile_draft(worker, row):
                        row["create_intent"] = False
                        self._stop(worker, row)
                        return True
                    return False
                if running:
                    status = self.service.status(row["environment_id"], timeout=RECOVERY_BUDGET_S)
                else:
                    status = self._observe_cleanup(worker, row, expected=expected)
                    if row.get("approval") and not (row.get("published") or row.get("approval_failed")):
                        return False
                    if self._stopped_expired(row):
                        self._settle_stopped(worker, row)
                        return True
                    age = _age(row.get("cleanup_since", row.get("created")))
                    if age is not None and age < FENCE_AFTER_S and not row.get("archive_sent"):
                        if status["phase"] != "deleted" and not row.get("onboarding_thread") and row.get("closed"):
                            row.pop("thread_checked", None)
                            self._recover_onboarding_thread(worker, row)
                        if row.get("onboarding_thread") and row.get("cleanup_reason") != "non_editable":
                            status = self._finish_onboarding(worker, row, status)
                if status.get("phase") != "deleted" or row.get("identity_conflict"):
                    return False
                with self.lock.acquire(timeout=0), slot.mutex.acquire(timeout=0):
                    if self.record(worker) != row or slot.holder() != held or self._reservation(row).dir != slot.dir:
                        return False
                    if slot.release(session=worker, worker=worker, stopped=True) != "released":
                        return False
                    self._remove_released(slot, worker)
                    return True

    def _cooldowns(self):
        fork = self.slot
        yield "profile", self.legacy_slot
        yield "fork", fork
        for path in fork.dir.parent.glob("draft-*"):
            if re.fullmatch("draft-[a-f0-9]{64}", path.name) and not path.is_symlink():
                yield path.name, ContainerLock(path, durable=True)

    def _recovery_targets(self):
        from .cloud_worker_env import _pending_record, _snapshot_pending

        for worker, row in self.records().items():
            if not row.get("reservation_released"):
                yield "lease", worker, row
        for scope, slot in (("profile", self.legacy_slot), ("account", self.slot)):
            held = slot.holder()
            if (
                held
                and (scope == "account" or held.get("state") == "stopping")
                and not str(held.get("session")).startswith("env-")
            ):
                yield scope, slot.dir.parent.name if slot.durable else "", held
        pending = _snapshot_pending(self.home)
        if pending.exists():
            yield "snapshot", "", _pending_record(pending)
        from .cloud_worker_env import compute_journals

        for name, _, record in compute_journals(self.home):
            yield "snapshot", name, record
        for key, slot in self._cooldowns():
            rec = slot._cooldown()
            if "retry_at" in rec:
                yield "cooldown", key, rec

    def recovery_status(self):
        """Only hashed identities leave the recovery journal."""
        from .install_mcp import launcher_command
        from .owned_compute import _display_command

        out = []
        for scope, key, record in self._recovery_targets():
            ref = _recovery_ref(scope, key, record)
            since = _stopped_since(record) or record.get("cleanup_since", record.get("created", record.get("since")))
            if scope == "snapshot" and since is None:
                from .cloud_worker_env import _snapshot_pending

                since = _snapshot_pending(self.home, key or None).stat().st_mtime
            age = _age(since)
            reason = record.get("cleanup_reason") or record.get("state", "publication_pending")
            expires = FENCE_AFTER_S
            if scope == "cooldown":
                reason = "capacity_refused"
                expires = record.get("estimate_s", 600)
                age = max(0, int(expires - self.legacy_slot.cooldown_left(record)))
            elif scope == "snapshot" and record.get("generation") and not record.get("operation"):
                reason = "approval_receipt_pending"
            command = _display_command(
                [launcher_command(), "--codex-home", str(self.home.resolve()), "env", "gc", "--recheck", ref, "--json"]
            )["action"]
            unknown = scope == "lease" and create_unknown(record)
            if unknown:
                reason = "create_unconfirmed"
            out.append(
                dict(
                    scope=scope,
                    ref=ref,
                    generation=ref[8:],
                    age_s=age,
                    cause="observation_failed" if record.get("observation_failed") else reason,
                    last_proof=record.get("last_phase") or ("operation" if record.get("operation") else None),
                    next_check_s=RECHECK_S,
                    expires_in_s=max(0, expires - age) if age is not None else None,
                    fenced=scope != "cooldown" and age is not None and age >= FENCE_AFTER_S,
                    command=command,
                    **({"suggested_action": _unknown_create_action(record, key)} if unknown else {}),
                )
            )
            if scope == "snapshot" and key and "generation" not in record:
                from .cloud_worker_env import bake_recovery

                out[-1].update(bake_recovery(self.home, key, record), recheck_command=command)
        return out

    def _recheck(self, scope, key, expected, *, force=False):
        from .cloud_worker_env import observe_snapshot
        from .worker_plane import _reconcile_profile_stop, recheck_account_reservation

        with request_deadline(time.monotonic() + RECOVERY_BUDGET_S):
            if scope == "lease":
                return self._check_lease(key, expected, force=force)
            if scope == "cooldown":
                return any(k == key and slot.retire_cooldown(expected) for k, slot in self._cooldowns())
            if scope == "snapshot":
                return observe_snapshot(self.asb, self.home, expected, name=key or None)
            if scope == "account":
                return recheck_account_reservation(self.home, self.backend, self.asb, (key, expected))
            view = _reconcile_profile_stop(self, expected, False)
            return bool(view and view["state"] == "released")

    def _recheck_ref(self, ref):
        result = dict(released=[], pending=[ref], active=[], status="still_fenced", reason="generation_changed")
        for scope, key, record in self._recovery_targets():
            if ref != _recovery_ref(scope, key, record):
                continue
            try:
                if self._recheck(scope, key, record, force=True):
                    if scope == "lease" and (row := self.record(key) or {}).get("reservation_released"):
                        return dict(
                            released=[],
                            pending=[],
                            active=[],
                            status="unverified_stopped",
                            cleanup=cleanup_report(row, key, home=self.home),
                        )
                    return dict(released=[ref], pending=[], active=[], status="reconciled")
                result["reason"] = "proof_pending"
                if scope == "snapshot" and key and "generation" not in record:
                    from .cloud_worker_env import bake_recovery

                    result.update(bake_recovery(self.home, key, record))
            except (BridgeError, OSError, Timeout, ValueError) as exc:
                result["reason"] = getattr(exc, "code", type(exc).__name__)
            break
        return result

    @staticmethod
    def _stopped_expired(row):
        return (
            row.get("last_phase") == "stopped"
            and not row.get("identity_conflict")
            and not row.get("approval_conflict")
            and not (row.get("approval") and not (row.get("published") or row.get("approval_failed")))
            and (_age(_stopped_since(row)) or 0) >= STOPPED_RETENTION_S
        )

    def _resume_release(self, worker, row):
        slot = self._reservation(row)
        if slot.owns(worker):
            self._observe_cleanup(worker, row)
            if row["last_phase"] != "deleted" and not self._stopped_expired(row):
                raise BridgeError("Awaiting stopped observation and grace period.", code="cleanup_pending")
        return self._settle_stopped(worker, row)

    def _settle_stopped(self, worker, row):
        if row.get("reservation_released"):
            return cleanup_report(row, worker, home=self.home)
        slot = self._reservation(row)
        if slot.owns(worker):
            if "compute" not in row and not row.get("release_pending"):
                held = slot.holder() or {}
                row["release_receipt"] = next(
                    (
                        item
                        for item in (held, *held.get("retiring", []))
                        if item.get("session") == worker == item.get("worker")
                    ),
                    None,
                )
            row.update(state="cleanup_pending", release_pending=True)
            self._store(worker, row)
            if slot.release(session=worker, worker=worker, stopped=True) != "released":
                raise BridgeError(
                    "Local reservation release is pending. Run dot_bridge env gc to recheck pending cleanup.",
                    code="cleanup_pending",
                )
        elif not row.get("release_pending") or not slot.released(worker, worker):
            raise ValidationError("The reservation changed. Recheck the current owner.")
        row.pop("release_pending", None)
        row.pop("release_receipt", None)
        row.update(state="unverified_stopped", reservation_released=True)
        self._store(worker, row)
        slot.settled(worker)
        return cleanup_report(row, worker, home=self.home)

    def _forget(self, worker, dry_run):
        with self._operation(worker):
            row = self.record(worker) or {}
            if "compute" in row:
                from .compute_draft import require, retirement_proof

                _, status = retirement_proof(self, worker, row)
                require(status.get("phase") == "deleted", "A compute draft requires confirmed deletion.")
                if not dry_run:
                    self._stop(worker, row)
                return dict(status="would_forget" if dry_run else "forgotten", worker=worker, phase="deleted")
            if row.get("state") not in ("unverified_stopped", "cleanup_pending") or not row.get("environment_id"):
                raise ValidationError("Choose a stopped cleanup record.")
            self._reservation(row)
            if (
                row.get("identity_conflict")
                or row.get("approval_conflict")
                or (row.get("approval") and not (row.get("published") or row.get("approval_failed")))
            ):
                raise ValidationError("Resolve the original approval and lease identity first.")
            status = (
                self.service.status(row["environment_id"], timeout=10)
                if dry_run
                else self._observe_cleanup(worker, row)
            )
            if status.get("phase") not in ("stopped", "deleted"):
                raise ValidationError("A current stopped or deleted observation is required.")
            if not dry_run:
                self._settle_stopped(worker, row)
                self._store(worker, None)
            return dict(status="would_forget" if dry_run else "forgotten", worker=worker, phase=status["phase"])

    @staticmethod
    def _matches_draft(folder, entry, rows):
        worker = entry.get("worker")
        row = rows.get(worker, {})
        return (
            worker
            and worker == entry.get("session")
            and row.get("mode") == "draft"
            and row.get("account") == folder.parent.name
            and row.get("environment_config_id")
            and ContainerLock.compute(folder.parent, row["environment_config_id"]).dir == folder
            and not row.get("reservation_released")
        )

    def _draft_owner(self, folder, held):
        from .profiles import discover_profiles
        from .slot_holders import same_draft_member

        unknown = dict(state="owner_unverified", recovery="Check this draft in its original profile.")
        try:
            homes = {}
            ambiguous = set()
            for profile in discover_profiles():
                if profile.codex_home in homes:
                    ambiguous.add(profile.codex_home)
                homes[profile.codex_home] = profile.name
            homes.setdefault(self.home, None)
            journals = [
                (home, profile, Environments(home, self.backend, self.asb).records()) for home, profile in homes.items()
            ]
        except (BridgeError, OSError):
            return unknown, None
        entries = [*held.get("retiring", []), held]
        matches = []
        for entry in entries:
            owners = []
            for home, profile, rows in journals:
                if self._matches_draft(folder, entry, rows):
                    worker = entry["worker"]
                    owners.append((home, profile, worker, rows[worker]))
            if len(owners) != 1:
                return unknown, None
            matches.extend(owners)
        pending = [m for m in matches if m[3].get("state") == "cleanup_pending"]
        selected = [m for m in pending if m[2] != held.get("worker")] or pending or matches
        if len(selected) != 1:
            return unknown, None
        home, profile, worker, row = selected[0]
        local_target = (worker, row) if pending and home == self.home else None
        if home in ambiguous or not same_draft_member(self.home, home, folder, compute_root(self.home, self.asb), row):
            return unknown, local_target
        state = row.get("state", "unknown")
        report = cleanup_report(row, worker, home=home) if pending else dict(state=state, recovery=f"Draft is {state}.")
        if profile:
            report.update(owner_profile=profile, recovery=report["recovery"] + f" Owning profile: {profile}.")
        prefix = f'dot_bridge --profile "{profile}"' if profile else "dot_bridge"
        report["next_call"] = f"{prefix} env gc --recheck {worker}" if pending else None
        return report, local_target

    def _draft_entry(self, folder, held):
        return self._draft_owner(folder, held)[0]

    def gc(self, *, automatic=False, recheck=None, forget=None, dry_run=False, compute_only=False):
        if compute_only:
            from .compute_draft import check_row, create_unconfirmed, operation, undispatched

            with operation(self, recheck, action="retirement"):
                row = self.record(recheck)
                if row is None:
                    return {"released": [], "absent": [recheck]}
                check_row(self, recheck, row)
                if row.get("state") != "cleanup_pending" and not undispatched(row) and not create_unconfirmed(row):
                    return {"active": [recheck]}
                return {"released": [recheck], "receipt": self._stop(recheck, row, recheck=True)}
        if forget is not None:
            return self._forget(forget, dry_run)
        if dry_run:
            raise ValidationError("--dry-run requires --forget.")
        alias_slot = None
        if isinstance(recheck, str) and re.fullmatch("draft-[a-f0-9]{8}", recheck):
            root = compute_root(self.home, self.asb)
            folders = [
                p for p in workspace_root(root).glob(recheck + "*") if re.fullmatch("draft-[a-f0-9]{64}", p.name)
            ]
            entry = dict(state="owner_unverified", recovery="Draft reservation changed or is ambiguous. List it again.")
            target = None
            if len(folders) == 1 and not folders[0].is_symlink():
                alias_slot = ContainerLock(folders[0], durable=True)
                if held := alias_slot.holder():
                    entry, target = self._draft_owner(folders[0], held)
            if target is None:
                return dict(
                    status=entry["state"], pending=[recheck], cleanup={recheck: entry}, recovery=entry["recovery"]
                )
            recheck, alias_row = target
        if isinstance(recheck, str) and re.fullmatch("managed-[a-f0-9]{32}", recheck):
            return self._recheck_ref(recheck)
        released, pending, active = [], [], []
        try:
            rows = {recheck: self.record(recheck) or {}} if isinstance(recheck, str) else self.records()
        except BridgeError as exc:
            result = {"released": [], "pending": ["leases"], "active": [], "error_code": exc.code}
            self._check_fork(result, inspect_only=True)
            if "managed_slot" not in result:
                raise
            return result
        if alias_slot and rows.get(recheck) != alias_row:
            return dict(status="owner_unverified", recovery="Draft reservation changed. List it again.")
        if recheck is not None:
            from .compute_draft import undispatched

            selected = rows.get(recheck, {}) if isinstance(recheck, str) else {}
            # A killed server leaves `starting`. The operation lock protects the lease of a live one.
            known = selected.get("state") in ("starting", "cleanup_pending", "unverified_stopped")
            if not known and not undispatched(selected):
                raise ValidationError("Choose a pending lease from dot_bridge env gc.")
        stopped = {}
        for worker in [recheck] if recheck is not None else rows:
            if recheck is None and rows[worker].get("reservation_released"):
                stopped[worker] = cleanup_report(rows[worker], worker, home=self.home)
                continue
            if automatic and rows[worker].get("state") == "running" and rows[worker].get("guarded"):
                try:
                    if self._recheck("lease", worker, rows[worker]):
                        released.append(worker)
                        continue
                except (Timeout, BridgeError, OSError):
                    pass
                active.append(worker)
                continue
            try:
                with self._operation(worker):
                    row = self.record(worker)
                    if alias_slot and (row != alias_row or alias_slot.holder() != held):
                        return dict(status="owner_unverified", recovery="Draft reservation changed. List it again.")
                    if not row:
                        continue
                    if row.get("state") == "running" and not self._leaving(worker, row):
                        if "compute" in row:
                            from .compute_draft import retirement_proof

                            _, status = retirement_proof(self, worker, row)
                            if status.get("phase") == "deleted":
                                self._stop(worker, row)
                                released.append(worker)
                                continue
                        active.append(worker)
                        continue
                    if (
                        automatic
                        and row.get("state") == "cleanup_pending"
                        and row.get("cleanup_reason")
                        in ("approved", "legacy_closed", "non_editable", "deleting", "deletion_unconfirmed")
                        and type(row.get("next_check")) in (float, int)
                        and 0 < row["next_check"] - time.time() <= RECHECK_S
                        and row.get("last_phase") != "deleted"
                    ):
                        pending.append(worker)
                        continue
                    receipt = self._stop(worker, row, recheck=recheck is not None)
                    if receipt.get("state") == "unverified_stopped":
                        stopped[worker] = receipt
                    else:
                        released.append(worker)
            except (Timeout, BridgeError, OSError) as exc:
                at_work = recheck is None and self._at_work(worker, (self.record(worker) or {}), exc)
                (active if at_work else pending).append(worker)
        result = {"released": released, "pending": pending, "active": sorted(active)}
        if stopped:
            result["unverified_stopped"] = stopped
        if pending:
            current = {recheck: self.record(recheck) or {}} if isinstance(recheck, str) else self.records()
            result["status"] = "cleanup_pending"
            result["cleanup"] = {w: cleanup_report(current.get(w, {}), w, home=self.home) for w in pending}
            result["recovery"] = next(iter(result["cleanup"].values()))["recovery"]
        if recheck is not None:
            return result
        self._check_fork(result)
        # Old versions reserved before journaling. Another profile may own the slot.
        root = compute_root(self.home, self.asb)
        with draft_mutex(root):
            known = self.records()
            for folder in workspace_root(root).glob("draft-*"):
                if not re.fullmatch("draft-[a-f0-9]{64}", folder.name):
                    continue
                held = ContainerLock(folder, durable=True).holder()
                if held and any(not self._matches_draft(folder, e, known) for e in (held, *held.get("retiring", []))):
                    entry = self._draft_entry(folder, held)
                    name = "draft" if entry["state"] == "owner_unverified" else folder.name[:14]
                    if entry["state"] in ("starting", "running"):
                        result["active"].append(name)
                        result.setdefault("other_leases", {})[name] = entry
                        continue
                    result["status"] = "cleanup_pending"
                    result["pending"].append(name)
                    result.setdefault("cleanup", {})[name] = entry
                    result.setdefault("recovery", entry["recovery"])
        return result

    def _check_fork(self, result, *, inspect_only=False):
        from .worker_plane import reconcile_managed_fork

        status = reconcile_managed_fork(self.home, self.backend, self.asb, inspect_only=inspect_only, diagnose=True)
        if status:
            result["managed_slot"] = status
            if status["state"] != "released" and (status["owner_liveness"] != "alive" or status.get("profile_slot")):
                result["status"] = "cleanup_pending"
                result["pending"].append("managed_fork")


class ManagedRecovery:
    """Independent of worker archive budgets. Each probe holds only its own operation lock."""

    LEASE_BATCH = 8

    def __init__(self, manager, stop):
        self.manager = manager
        self.stop = stop
        self.tasks = {}
        self.cursor = 0
        self.next_wake = 0.0

    def run(self):
        while not self.stop.is_set():
            self.next_wake = time.time() + RECHECK_S
            self.tick()
            if self.stop.wait(max(0, self.next_wake - time.time())):
                break

    def tick(self):
        from .cloud_worker_env import _pending_record, _snapshot_pending
        from .compute_maintenance import looked_after

        self.tasks = {k: t for k, t in self.tasks.items() if t.is_alive()}
        started = []
        manager = self.manager

        def launch(scope, key, probe):
            identity = (scope, key)
            if self.stop.is_set() or identity in self.tasks:
                return

            def run():
                unasked.set(True)  # In the context of this thread alone.
                try:
                    if not self.stop.is_set():
                        with request_deadline(time.monotonic() + RECOVERY_BUDGET_S):
                            probe()
                except (Exception, HandedOver):
                    # A failed read, a user's command that waits, a busy writer or unavailable transport leaves the
                    # reservation intact. Retry from the current record next tick.
                    return

            task = threading.Thread(target=run, daemon=True, name="managed-recheck-" + scope)
            try:
                task.start()
            except RuntimeError:
                return
            self.tasks[identity] = task
            started.append(task)

        def account():
            slot = manager.slot
            if held := slot.holder():
                manager._recheck("account", slot.dir.parent.name, held)

        def profile():
            held = manager.legacy_slot.holder()
            if held and held.get("state") == "stopping" and not str(held.get("session")).startswith("env-"):
                manager._recheck("profile", "", held)

        def cooldowns():
            for _, slot in manager._cooldowns():
                try:
                    record = slot._cooldown()
                    if "retry_at" in record and not slot.cooldown_left(record):
                        slot.retire_cooldown(record)
                except (OSError, Timeout, BridgeError):
                    continue

        launch("cooldown", "", cooldowns)
        launch("account", "", account)
        launch("profile", "", profile)
        pending = _snapshot_pending(manager.home)
        if pending.exists():
            launch("snapshot", "", lambda: manager._recheck("snapshot", "", _pending_record(pending)))
        from .cloud_worker_env import compute_journals

        # compute's own interrupted publications are resumed from their scoped journals too.
        for name, _, record in compute_journals(manager.home):
            launch("snapshot", name, lambda n=name, r=record: manager._recheck("snapshot", n, r))
        try:
            rows = list(manager.records(errors={}).items())
        except BridgeError:
            return started
        from .compute_lifecycle import renewal_target
        from .compute_draft import service_time

        now = time.time()
        current = service_time(now)
        for _, row in rows:
            member = row.get("compute") or {}
            grant = member.get("grant")
            if (
                row.get("state") == "running"
                and "guest_options" in member
                and not member.get("replaced")
                and isinstance(grant, (float, int))
                and current < grant < renewal_target(row)
            ):
                # Leave another ownership-checked attempt before this short grant ends,
                # including when the current probe is pending or its response was lost.
                self.next_wake = min(self.next_wake, now + (grant - current) / 2)
        if rows:
            offset = self.cursor % len(rows)
            capacity = self.LEASE_BATCH - sum(scope == "lease" for scope, _ in self.tasks)
            for worker, row in rows[offset:] + rows[:offset]:
                if capacity <= 0:
                    break
                self.cursor += 1
                if row.get("state") == "unverified_stopped" and row.get("reservation_released"):
                    continue
                if row.get("approval") and not (row.get("published") or row.get("approval_failed")):
                    continue
                if looked_after(manager, row):
                    continue
                if ("lease", worker) not in self.tasks:
                    launch("lease", worker, lambda w=worker, r=row: manager._recheck("lease", w, r))
                    capacity -= 1
        return started


def doctor_environments(home, backend, asb):
    from .reservations import account_warnings, reconcile_beside_gc

    manager = Environments(home, backend, asb)
    root = compute_root(home, asb)
    reconcile_beside_gc(manager, root)
    return {**manager.gc(automatic=True), **account_warnings(manager, root)}


def local_managed_recovery(home, report, *, inspect_fork=False):
    """Share the same read-only view between local doctor and recovery status."""
    from types import SimpleNamespace

    from .auth import AuthManager

    # Only a shared compute directory needs an account identity. Never refresh
    # credentials or open a transport to enumerate the profile's local evidence.
    account = None
    if (Path.home() / ".dot_bridge" / "compute").is_dir():
        account = SimpleNamespace(auth=AuthManager(home))
    manager = Environments(home, None, account)
    try:
        targets = manager.recovery_status()
    except (BridgeError, OSError, Timeout, ValueError) as exc:
        report["recovery_status_error"] = getattr(exc, "code", type(exc).__name__)
        if account is None:
            return
        # Preserve profile evidence when the shared account cannot be verified.
        manager = Environments(home, None, None)
        targets = manager.recovery_status()
    if targets:
        report["managed_recovery"] = targets
    if inspect_fork:
        from .reservations import account_warnings

        report.update(account_warnings(manager, compute_root(home, manager.asb)))
        manager._check_fork(report, inspect_only=True)


def doctor_cleanup(home, args):
    """Keep doctor offline unless the local registry records work to retire."""
    from filelock import Timeout

    from .asb import AsbClient
    from .auth import AuthManager
    from .backend import DotsBackendClient

    try:
        local = getattr(args, "local_only", False)
        try:
            manager = Environments(home, None, None)
            records = manager.records()
        except BridgeError as exc:
            records = {}
            pending = ["leases"]
            report = {"released": [], "pending": pending, "active": [], "error_code": exc.code}
            local = True
        else:
            retained = {
                name: cleanup_report(row, name, home=home)
                for name, row in records.items()
                if row.get("reservation_released")
            }
            pending = [
                name
                for name, row in records.items()
                if name not in retained
                if row.get("state") != "running" and not (row.get("state") == "starting" and manager.busy(name))
            ]
            report = {
                "released": [],
                "pending": sorted(pending),
                "active": sorted(records.keys() - set(pending) - retained.keys()),
            }
            if retained:
                report["unverified_stopped"] = retained
        stopping = (ContainerLock(home).holder() or {}).get("state") == "stopping"
        if args is None:
            if stopping:
                report["pending"].append("managed_fork")
            return report
        # Account reservations outlive both the registry and the managed gate. Check even a cold profile.
        roots = (home / ".dot_bridge" / "compute", Path.home() / ".dot_bridge" / "compute")
        if (
            not stopping
            and not records
            and not (home / ".dot_bridge" / "cloud-snapshot.pending").exists()
            and not any(root.is_dir() for root in roots)
        ):
            return report
        if local:
            local_managed_recovery(home, report, inspect_fork=True)
            return report
        auth = AuthManager(home, allow_direct_refresh=args.allow_direct_refresh)
        with DotsBackendClient(auth, base_url=args.base_url) as backend, AsbClient(auth, asb_url=args.asb_url) as asb:
            manager = Environments(home, backend, asb)
            report = doctor_environments(home, backend, asb)
            try:
                if "error_code" not in report and (targets := manager.recovery_status()):
                    report["managed_recovery"] = targets
            except (BridgeError, OSError, Timeout) as exc:
                report["recovery_status_error"] = getattr(exc, "code", type(exc).__name__)
            return report
    except (BridgeError, OSError, Timeout) as exc:
        return {"pending": True, "error_code": getattr(exc, "code", "registry_unavailable")}


def executor_preflight(home, backend, asb, *, target=None, worker=None):
    """Return readiness, verified slot labels and retry guidance. Never run a probe command."""
    kind = "worker" if worker else CLI_TARGETS.get(target, "managed")

    def result(code=None, delay=0):
        out = {"target": kind, "ready": code is None}
        if worker and code in ("unknown_id", "environment_not_found", "cloud_env_expired"):
            out["next_command"] = (
                "dot_bridge compute list" if _HANDLE.fullmatch(worker) else "dot_bridge dot-worker list"
            )
        if code:
            out["error_code"] = code
        if isinstance(delay, (int, float)) and math.isfinite(delay) and delay > 0:
            out["retry_after_s"] = math.ceil(delay)
        return out

    try:
        if kind == "managed":
            from .cloud_worker_env import resolve
            from .slot_holders import profile_holder
            from .worker_plane import _parse_registry, managed_reservation_status

            gate = ContainerLock(home)
            if held := gate.holder():
                if held.get("state") == "stopping":
                    out = {**result("cloud_env_busy"), "state": "stopping", "next_call": "dot_bridge env gc"}
                else:
                    out = result("cloud_env_busy", 120)
                label = profile_holder(home, held)
                if label["handle"]:
                    out["holder"] = label
                return out
            if left := gate.cooldown_left():
                return result("cloud_env_busy", left)
            try:
                selection = resolve(asb, home, use_cache=False)
            except BridgeError as exc:
                return {
                    **result("cloud_env_config_error"),
                    "suggested_action": str(exc),
                    "next_call": exc.details.get("next_call", "dot_bridge configuration verify"),
                    **exc.details,
                }
            if selection.source == "fallback:base":
                return {
                    **result("cloud_env_config_error"),
                    "next_call": "dot_bridge configuration create"
                    if selection.needs_setup
                    else "dot_bridge configuration show",
                }
            from .worker_plane import WorkerRegistry

            registry = WorkerRegistry(home / ".dot_bridge" / "workers")
            try:
                rows = _parse_registry(read_shared(registry.path))
            except FileNotFoundError:
                rows = {}
            busy = managed_reservation_status(home, backend, asb, rows)
            out = result("cloud_env_busy", busy["retry_after_s"]) if busy else result()
            if busy and isinstance(busy.get("holder"), dict) and busy["holder"].get("handle"):
                out["holder"] = busy["holder"]
                out.update({k: busy[k] for k in ("inspect_command", "owner_liveness", "acquired_at") if k in busy})
            return out
        service = EnvService(asb)
        if kind == "pc":
            env_id = computer_environment(backend, "user")
        else:
            selected = resolve_target(home, backend, asb, target=target, worker=worker)
            env_id = selected.env_id
            service = selected.service or service
        status = service.status(env_id)
        if status.get("failure") == "caas_session_limit_reached":
            return result("cloud_env_busy", 5)
        if status.get("status") == "connected" and status.get("phase") == "running" and not status.get("failure"):
            return result()
        return result(
            "cloud_env_connecting" if status.get("status") == "connecting" else "cloud_env_offline",
            status.get("retry_after_s"),
        )
    except (BridgeError, Timeout, OSError, AttributeError, TypeError, ValueError) as exc:
        if isinstance(exc, BridgeError):
            out = result(exc.code, getattr(exc, "retry_after", None))
            out["detail"] = str(exc)
            if reason := exc.details.get("reason"):
                out["reason"] = reason
            return out
        return {
            **result("environment_unverified"),
            "detail": "Could not verify executor readiness. Retry preflight in the same profile.",
        }


def add_env_commands(envsub, sub_globals):
    start = envsub.add_parser(
        "start",
        parents=[sub_globals],
        help="Start a lease without a model turn. A fork needs a source thread and holds the container fork "
        "slot. Use --draft for a draft. Container quota usage is unmeasured. Inspect with compute list or "
        "env status and stop with env stop.",
    )
    start.add_argument(
        "--draft",
        action="store_true",
        help="Start a draft instead of a no-turn fork: a container with no thread on your worker "
        "configuration (or a numbered worker configuration). Bridge limit: one draft per "
        "configuration (draft slot). Stop it with env stop.",
    )
    start.add_argument(
        "--config-name",
        metavar="NAME",
        help="With --draft, take exactly this worker configuration. Without it a start takes any free one: "
        "'dot-bridge cloud worker' or a numbered one.",
    )
    start.add_argument(
        "--allow-adoption",
        action="store_true",
        help="Let a local stdio session take ownership with env_start(adopt_worker=HANDLE).",
    )
    start.add_argument("--proxy", action="store_true", help="Install guest shell proxy and trusted CA settings.")
    check = envsub.add_parser("preflight", parents=[sub_globals], help="Check executor readiness without executing.")
    targets = check.add_mutually_exclusive_group()
    targets.add_argument("--worker")
    targets.add_argument("--target", choices=tuple(CLI_TARGETS))
    stop = envsub.add_parser("stop", parents=[sub_globals], help="Close and verify a standalone environment.")
    stop.add_argument("--worker", required=True, help="Lease handle (env-<32 hex>) returned by env start.")
    stop.add_argument("--recover", action="store_true", help="Stop a verified orphan after its MCP owner exits.")
    stop.add_argument(
        "--yes",
        action="store_true",
        help="Stop a compute lease without looking for unsaved work and without a question, as in compute down.",
    )
    gc = envsub.add_parser("gc", parents=[sub_globals], help="Retry unfinished cleanup, preserving running leases.")
    action = gc.add_mutually_exclusive_group()
    action.add_argument(
        "--forget", metavar="HANDLE", help="Clear a locally recorded stopped lease after a status check."
    )
    gc.add_argument("--dry-run", action="store_true", help="Preview --forget without changing the lease.")
    action.add_argument(
        "--recheck",
        metavar="HANDLE",
        help="Recheck one pending lease and look again for its original onboarding thread.",
    )


def env_command(args, home, backend, asb):
    env = Environments(home, backend, asb)
    if args.env_verb == "start":
        return env.start(
            draft=args.draft,
            proxy=args.proxy,
            transferable=getattr(args, "allow_adoption", False),
            config_name=getattr(args, "config_name", None),
        )
    if args.env_verb == "preflight":
        return executor_preflight(home, backend, asb, target=args.target, worker=args.worker)
    if args.env_verb == "stop":
        return env.stop(args.worker, recover=getattr(args, "recover", False))
    if args.env_verb == "gc":
        return env.gc(
            recheck=getattr(args, "recheck", None),
            forget=getattr(args, "forget", None),
            dry_run=getattr(args, "dry_run", False),
        )
    raise ValidationError("Unknown lifecycle command.")
