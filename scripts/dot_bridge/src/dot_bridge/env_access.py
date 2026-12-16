# SPDX-License-Identifier: 0BSD
"""Direct, agent-free access to a cloud environment through EnvironmentService.

Targets:

* `worker`: the managed container of a live bound worker (an agent_spawn name, a worker key, or a
  `workers list` key-hash prefix). The container is shared with that worker's own turns.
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
import hashlib
import json
import math
import os
import posixpath
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from .analytics import _ensure_private_dir
from .cloud_env import EnvService, computer_environment, managed_cwd
from .container_lock import ContainerLock, compute_root, draft_mutex
from .errors import AsbRpcError, BridgeError, CloudEnvBusyError, ValidationError
from .fileio import atomic_replace
from .worker_plane import ACTIVE_STATES, WorkerRegistry, key_hash, short_hash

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
"""
# Size (through a symlink) and hash of a regular file. Hashing stdin keeps the file name out of the
# output, so a backslash or newline in it cannot change the line format.
STAT_SCRIPT = r"""set -e
f=$1
[ -f "$f" ] || { echo DOT_BRIDGE_NOT_A_FILE >&2; exit 2; }
stat -L -c %s -- "$f"
sha256sum < "$f"
"""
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

    @property
    def label(self) -> str:
        return short_hash(self.env_id, 12)

    def describe(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": self.kind, "environment": self.label}
        if self.worker:
            out["worker"] = self.worker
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
        row = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return row if isinstance(row, dict) and row.get("name") == name else None


def resolve_worker_row(home: Path, token: str) -> tuple[str, dict[str, Any]]:
    """(key hash, registry row) for an agent_spawn name, a worker key, or a key-hash prefix (8+ hex)."""
    if not isinstance(token, str) or not token.strip():
        raise ValidationError("A worker name or key is required.")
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
            raise ValidationError("Ambiguous worker key prefix.")
    raise BridgeError("Unknown worker. Check `dot_bridge workers list` or agent_list.", code="unknown_id")


def resolve_target(
    home: Path, backend: Any, asb: Any, *, worker: str | None = None, target: str | None = None
) -> Target:
    if bool(worker) == bool(target):
        raise ValidationError("Name exactly one of --worker or --target (dot-workspace or pc).")
    if target:
        kind = CLI_TARGETS.get(target, target)
        if kind not in ("dot_workspace", "pc"):
            raise ValidationError("--target must be dot-workspace or pc (use --worker for a worker container).")
        return Target(kind, computer_environment(backend, "openai_cloud" if kind == "dot_workspace" else "user"))
    if isinstance(worker, str) and _HANDLE.fullmatch(worker):
        return Environments(home, backend, asb).target(worker)
    khash, row = resolve_worker_row(home, str(worker))
    env = row.get("environment") if isinstance(row.get("environment"), dict) else {}
    if env.get("mode") != "managed":
        raise ValidationError("That worker has no managed container (it was not started with environment=managed).")
    if row.get("status") not in ACTIVE_STATES or not isinstance(row.get("thread_id"), str):
        raise BridgeError(
            "That worker is closed; its container stopped with it.",
            code="cloud_env_expired",
        )
    env_id = managed_environment_id(asb, backend, row["thread_id"])
    if env_id is None:
        raise BridgeError(
            "The worker's container is not provisioned yet: it starts on the worker's first turn.",
            code="environment_not_ready",
        )
    if row.get("stop_environment_id", env_id) != env_id:
        raise BridgeError("Managed attachment changed.", code="environment_unverified")
    return Target("worker", env_id, worker=khash[:12], mode="managed")


def _environment_id(row: Any) -> str:
    if isinstance(row, dict):
        ids = [row[k] for k in ("environmentId", "environment_id") if k in row]
        if ids and all(isinstance(v, str) and v and v.strip() == v == ids[0] for v in ids):
            return ids[0]
    raise BridgeError("Invalid environment identity.", code="environment_unverified")


def managed_environment_id(asb: Any, backend: Any, thread_id: str) -> str | None:
    """Select a unique thread attachment after excluding a complete account computer inventory."""
    res = asb.read_thread(thread_id)
    thread = res.get("thread") if isinstance(res, dict) else None
    if not isinstance(thread, dict) or thread.get("id", thread_id) != thread_id:
        raise BridgeError("Cannot verify worker thread.", code="environment_unverified")
    envs = thread.get("environments", [])
    values = envs.get("values") if isinstance(envs, dict) else envs
    if not isinstance(values, list):
        raise BridgeError("Invalid worker attachments.", code="environment_unverified")
    candidates = {_environment_id(env) for env in values}
    if not candidates:
        return None
    remaining = _other_environments(backend, candidates)
    if len(remaining) == 1:
        return remaining.pop()
    if remaining:
        raise BridgeError("Ambiguous managed attachments.", code="environment_unverified")
    raise BridgeError(
        "The worker's thread holds only the PC relay or the Dot workspace, not a managed container; refusing.",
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
        self.service = EnvService(asb)
        self.target = target
        self.chunk_bytes = int(chunk_bytes)
        self.audit = AuditLog(home)
        self.clock = clock

    def _allow(self, verb: str) -> None:
        if self.target.kind == "pc" and verb not in PC_VERBS:
            raise ValidationError(PC_REFUSAL, code="environment_unsupported")

    def _audited(self, verb: str, fn: Callable[[], dict[str, Any]], **fields: Any) -> dict[str, Any]:
        t0 = self.clock()
        row: dict[str, Any] = {"verb": verb, "target_kind": self.target.kind, "target": self.target.label, **fields}
        if self.target.worker:
            row["worker_hash"] = _sha(self.target.worker)
        try:
            out = fn()
        except BaseException as exc:
            # Every failure is recorded, remote operations may already have happened. The error code is
            # the typed code or the exception class name, never its message.
            if isinstance(exc, BridgeError):
                code = exc.code
            else:
                code = type(exc).__name__ if isinstance(exc, Exception) else "interrupted"
            row.update(ok=False, error_code=code, duration_ms=int((self.clock() - t0) * 1000))
            try:
                self.audit.record(row)
            except Exception:  # noqa: BLE001 - the original error is the one the caller must see
                pass
            raise
        row.update(ok=True, duration_ms=int((self.clock() - t0) * 1000))
        for key in ("exit_code", "bytes", "parts"):
            if key in out:
                row[key] = out[key]
        self.audit.record(row)
        out["duration_ms"] = row["duration_ms"]
        return out

    def _default_cwd(self) -> str | None:
        return managed_cwd() if self.target.kind == "worker" else None

    # read-only verbs

    def status(self) -> dict[str, Any]:
        out = {"target": self.target.describe(), **self.service.status(self.target.env_id)}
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

    def info(self) -> dict[str, Any]:
        result = {"target": self.target.describe(), **self.service.info(self.target.env_id)}
        self._record_probe("info")
        return result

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
        if res["exit_code"] is None:
            raise BridgeError(f"{what}: the environment reported no exit code.", code="exit_code_missing")
        if res["exit_code"] != 0:
            raise BridgeError(f"{what} failed in the environment (exit {res['exit_code']}).", code="env_command_failed")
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
                raise BridgeError("Could not read the remote file's size.", code="env_bad_response")
            size = int(probe[0])
            if len(probe) > 1:
                head_dir = probe[1]
                if not _PULL_DIR_RE.fullmatch(head_dir):
                    raise BridgeError("The environment returned an unexpected directory.", code="env_bad_response")
                try:
                    data = self.service.read_file(env, head_dir + "/head")
                finally:
                    self._cleanup(head_dir)
            else:
                data = self.service.read_file(env, target)
                size = len(data)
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
        digest = hashlib.sha256(data).hexdigest()
        parent = posixpath.dirname(target) or "/"
        self._check(["mkdir", "-p", "--", parent], "mkdir")
        prefix = posixpath.join(parent, ".dot_bridge-partial.")
        stage = self._check(["mktemp", "-d", "--", prefix + "XXXXXXXXXX"], "mktemp").strip()
        rest = stage[len(prefix) :]
        if not stage.startswith(prefix) or len(rest) != 10 or not rest.isalnum():
            raise BridgeError("mktemp returned an unexpected directory.", code="env_bad_response")
        parts = max(1, math.ceil(len(data) / self.chunk_bytes))
        try:
            if parts == 1:
                self.service.write_file(env, stage + "/data", data)
            else:
                for n in range(parts):
                    chunk = data[n * self.chunk_bytes : (n + 1) * self.chunk_bytes]
                    self.service.write_file(env, f"{stage}/p.{n:06d}", chunk)
            res = self.service.execute(
                env,
                ["bash", "-c", PUT_FINALIZE_SCRIPT, "_", stage, target, digest, str(parts), mode],
                timeout_ms=120_000,
                output_bytes_cap=DEFAULT_OUTPUT_CAP,
            )
            if res["exit_code"] == EXIT_SHA_MISMATCH:
                raise BridgeError(
                    "Upload integrity check failed (sha256 mismatch); nothing was kept.", code="env_integrity"
                )
            if res["exit_code"] == EXIT_TARGET_IS_DIR:
                raise BridgeError("The target is a directory; name a file path.", code="env_target_is_directory")
            if res["exit_code"] is None:
                raise BridgeError("rename: the environment reported no exit code.", code="exit_code_missing")
            if res["exit_code"] != 0:
                raise BridgeError(
                    f"rename failed in the environment (exit {res['exit_code']}).", code="env_command_failed"
                )
        finally:
            self._cleanup(stage)
        return {"target": self.target.describe(), "path": target, "bytes": len(data), "parts": parts, "sha256": digest}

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
        if dest.exists() and not force:
            raise ValidationError(f"{dest} exists; pass --force to replace it.")

        def run() -> dict[str, Any]:
            env = self.target.env_id
            meta = self._check(["bash", "-c", STAT_SCRIPT, "_", source], "stat").splitlines()
            size_text = meta[0].strip() if meta else ""
            digest = _sha_of(meta[1]) if len(meta) > 1 else None
            if not size_text.isdigit() or digest is None:
                raise BridgeError("Could not read the remote file's size and hash.", code="env_bad_response")
            size = int(size_text)
            parts = max(1, math.ceil(size / self.chunk_bytes))
            if parts == 1:
                data = self.service.read_file(env, source)
            else:
                tmp = self._check(["bash", "-c", SPLIT_SCRIPT, "_", str(self.chunk_bytes), source], "split").strip()
                if not _PULL_DIR_RE.fullmatch(tmp):
                    raise BridgeError("split returned an unexpected directory.", code="env_bad_response")
                try:
                    data = b"".join(self.service.read_file(env, f"{tmp}/p.{n:06d}") for n in range(parts))
                finally:
                    self._cleanup(tmp)
            # Count what arrived; a declared size is never trusted on its own.
            if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
                raise BridgeError("Download integrity check failed (size or sha256 mismatch).", code="env_integrity")
            _write_local(dest, data, force=force)
            return {"target": self.target.describe(), "path": source, "bytes": size, "parts": parts, "sha256": digest}

        return self._audited("pull", run, path_sha256=_sha(source))


def _write_local(dest: Path, data: bytes, *, force: bool) -> None:
    """Write `data` to a fresh, uniquely named sibling (O_EXCL: an existing file or symlink there is never
    opened), then publish it. Without `force` the publish is a hard link, which fails if the destination
    appeared meanwhile; with it, an atomic replace."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    for _ in range(16):
        tmp = dest.with_name(f".{dest.name}.{secrets.token_hex(6)}{PARTIAL_SUFFIX}")
        try:
            fd = os.open(str(tmp), flags, 0o666)
            break
        except FileExistsError:
            continue
    else:
        raise BridgeError("Could not create a private temporary file beside the destination.", code="local_io")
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
    home: Path, backend: Any, asb: Any, *, worker: str | None = None, target: str | None = None, **kwargs: Any
) -> EnvAccess:
    return EnvAccess(home, asb, resolve_target(home, backend, asb, worker=worker, target=target), **kwargs)


# Standalone leases survive a CLI process. There is no upstream draft inventory.
_HANDLE = re.compile(r"env-[0-9a-f]{32}")


def _computer_inventory(backend):
    try:
        listed = backend.list_computers(include_cloud=True)
    except (AttributeError, TypeError, BridgeError, OSError, ValueError):
        listed = None
    keys = [k for k in ("items", "computers") if isinstance(listed, dict) and k in listed]
    if (
        len(keys) != 1
        or not isinstance(listed[keys[0]], list)
        or any(listed.get(k) for k in ("has_more", "hasMore", "next_cursor", "nextCursor", "next", "error"))
    ):
        raise BridgeError("Cannot verify the account computer inventory.", code="environment_unverified")
    return listed[keys[0]]


def _verified_computers(backend):
    """Only PCs and the built-in workspace can remain when managed capacity is clear."""
    seen = set()
    for computer in _computer_inventory(backend):
        identity = _environment_id(computer)
        if identity in seen or computer.get("kind") not in ("user", "openai_cloud"):
            raise BridgeError(
                "Computer inventory is ambiguous. Retry dot_bridge env gc.", code="environment_unverified"
            )
        seen.add(identity)
    return seen


def _other_environments(backend, candidates):
    return candidates - {_environment_id(row) for row in _computer_inventory(backend)}


def _check_attachment(lease, backend, asb):
    env = lease.get("environment_id")
    if lease["mode"] == "fork":
        attached = managed_environment_id(asb, backend, lease["thread_id"])
        if not attached or (env and attached != env):
            raise BridgeError("Missing or changed managed attachment.", code="environment_unverified")
        return attached
    if not env or not _other_environments(backend, {env}):
        raise BridgeError("Unverified draft environment.", code="environment_unverified")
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
DRAFT_SETTLE_S = 180.0


class Environments:
    """Direct EnvironmentService leases. Never acquire a worker or submit a model turn."""

    def __init__(self, home, backend, asb):
        self.home, self.backend, self.asb = home, backend, asb
        self.path = home / ".dot_bridge" / "env" / "leases.json"
        self.lock = FileLock(str(self.path) + ".lock", timeout=15)
        self.legacy_slot = ContainerLock(home)
        self.service = EnvService(asb)

    @property
    def slot(self):
        return ContainerLock.compute(compute_root(self.home, self.asb))

    def _reservation(self, row):
        if "account" not in row:
            return self.legacy_slot
        root = compute_root(self.home, self.asb)
        if root.name != row["account"]:
            raise BridgeError("Compute account changed.", code="environment_unverified")
        return ContainerLock.compute(root, row["environment_config_id"] if row["mode"] == "draft" else None)

    def records(self):
        try:
            rows = json.loads(self.path.read_text(encoding="utf8"))
            if isinstance(rows, dict) and all(
                _HANDLE.fullmatch(k) and isinstance(v, dict) and v.get("mode") in ("fork", "draft")
                for k, v in rows.items()
            ):
                return rows
        except FileNotFoundError:
            return {}
        except (ValueError, OSError):
            pass
        raise BridgeError("Cannot read environment leases.", code="invalid_registry")

    def _save(self, rows):
        from .sessions import _atomic_write_json

        _atomic_write_json(self.path, rows)

    def _operation(self, worker):
        if not isinstance(worker, str) or not _HANDLE.fullmatch(worker):
            raise BridgeError("Unknown standalone environment.", code="unknown_id")
        return FileLock(str(self.path.parent / (worker + ".lock")), timeout=0)

    def _store(self, worker, row):
        # Only the operation lock spans RPCs. Merge concurrent updates to unrelated handles.
        with self.lock:
            rows = self.records()
            if row is None:
                rows.pop(worker, None)
            else:
                rows[worker] = row
            self._save(rows)

    def target(self, worker, *, owner=None):
        row = self.records().get(worker)
        if not row or row["state"] != "running" or (owner is not None and row.get("owner") != _sha(owner, 64)):
            raise BridgeError("Environment is no longer available.", code="cloud_env_expired")
        held = self._reservation(row).holder()
        if not held or held.get("session") != worker or held.get("worker") != worker:
            raise BridgeError("Lease owner unverified.", code="environment_unverified")
        env = _check_attachment(row, self.backend, self.asb)
        return Target("worker", env, worker=worker, started=row["created"], mode=row["mode"])

    def _create(self, pool, row, save):
        from .cloud_worker_env import ConfigService, _field
        from .worker_plane import ORBIT_ORIGINATORS, _fork_identity

        if row["mode"] == "draft":
            service = ConfigService(self.asb)
            row["create_intent"] = True
            row["create_at"] = time.time()
            save()
            # Both launch paths select a vacant, private, owned config under the account draft mutex.
            try:
                res = service._call(
                    "CREATE_ONBOARDING",
                    {"environment_config_id": row["environment_config_id"], "start_thread": False},
                    timeout=120,
                )
            except (BridgeError, TimeoutError, ConnectionError) as exc:
                from .asb import rejected_before_commit

                if not rejected_before_commit(exc) and getattr(exc, "status_code", None) != 409:
                    self._observe_lost_create(service, row, save)
                raise
            if not _field(res, "draft_id") and not _field(res, "environment_id"):
                self._observe_lost_create(service, row, save)
            row.update(draft_id=_field(res, "draft_id"), environment_id=_field(res, "environment_id"))
            save()
            if not all(isinstance(v, str) and v.strip() == v and v for v in (row["draft_id"], row["environment_id"])):
                raise BridgeError("Incomplete draft receipt.", code="environment_unverified")
        else:
            source = next(
                (
                    s
                    for s in pool.discover_sources()
                    if s.originator in ORBIT_ORIGINATORS and s.first_turn_id and not s.archived
                ),
                None,
            )
            if not source:
                raise BridgeError("No Orbit source. Try --draft.", code="worker_unavailable")
            envs, config = pool.resolve_environment_config()
            row["configuration"] = {k: config[k] for k in ("source", "fallback", "detail") if k in config}
            from .asb import rejected_before_commit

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
                save()
                pool._finish_dispatch(ref, made=tid)
        row["environment_id"] = _check_attachment(row, self.backend, self.asb)
        save()

    def _wait(self, env, *, starting, cancel=None):
        from .cloud_env import PHASE_STOPPED

        end = time.monotonic() + (210 if starting else 90)
        while time.monotonic() < end:
            if cancel and cancel.is_set():
                raise BridgeError("Environment startup cancelled.", code="cancelled")
            try:
                status = self.service.status(env)
                if starting and status.get("failure") == "caas_session_limit_reached":
                    raise CloudEnvBusyError("Cloud session limit reached.")
                if not starting and status["phase"] == "deleted":
                    return status
                if starting and (status["phase"] in PHASE_STOPPED or status.get("failure")):
                    raise BridgeError("Environment terminated during startup.", code="cloud_env_expired")
                if starting and status["status"] == "connected" and status["phase"] == "running":
                    self.service.info(env)
                    return status
            except BridgeError as exc:
                if exc.code not in ("cloud_env_offline", "cloud_env_connecting", "timeout_error"):
                    raise
            time.sleep(2)
        raise BridgeError("Environment transition unconfirmed.", code="timeout_error")

    def _claim(self, pool, worker, row, root, candidates):
        with self.lock:
            rows = self.records()
            legacy = self.legacy_slot.holder()
            if any("account" not in r for r in rows.values()) or (
                legacy and (row["mode"] == "fork" or str(legacy.get("session", "")).startswith("env-"))
            ):
                raise CloudEnvBusyError("Check existing compute leases.", retry_after=120)
            if row["mode"] == "fork" and (busy := pool.managed_slot_busy()):
                raise CloudEnvBusyError("Managed slot busy.", retry_after=busy["retry_after_s"])
            retry = None
            for config in candidates:
                if any(r["mode"] == row["mode"] and r.get("environment_config_id") == config for r in rows.values()):
                    continue
                slot = ContainerLock.compute(root, config)
                try:
                    slot.acquire(client="env", session=worker, worker=worker)
                except CloudEnvBusyError as exc:
                    retry = min(retry or 600, exc.retry_after or 120)
                    continue
                row["environment_config_id"] = config
                try:
                    self._store(worker, row)
                except BaseException:
                    slot.release(session=worker, worker=worker, stopped=True, provisioned=False)
                    raise
                return slot
            raise CloudEnvBusyError("No free compute slot.", retry_after=retry or 120)

    def _launch(self, pool, worker, row, root, cancel):
        from .asb import rejected_before_commit
        from .cloud_worker_env import ConfigService

        draft = row["mode"] == "draft"
        rejected = set()
        while True:
            candidates = (
                [c for c in ConfigService(self.asb).draft_candidates() if c not in rejected] if draft else [None]
            )
            slot = self._claim(pool, worker, row, root, candidates)
            try:
                if cancel and cancel.is_set():
                    raise BridgeError("Environment startup cancelled.", code="cancelled")
                self._create(pool, row, lambda: self._store(worker, row))
                return slot
            except AsbRpcError as exc:
                conflict = (
                    draft
                    and exc.status_code == 409
                    and str(exc.rpc_code).upper() in ("10", "ABORTED")
                    and not exc.__cause__
                )
                if conflict or rejected_before_commit(exc):
                    row["create_intent"] = False
                if isinstance(exc, CloudEnvBusyError):
                    exc.retry_after = slot.note_refused(exc.retry_after)
                if not conflict:
                    raise
                rejected.add(row["environment_config_id"])
                self._stop(worker, row)
                row.update(state="starting", create_intent=False)
                row.pop("environment_config_id", None)

    def start(self, *, draft=False, cancel=None, owner=None, proxy=False):
        from contextlib import nullcontext

        from .worker_plane import WorkerPool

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
        pool = WorkerPool(self.home, self.backend, self.asb, diagnostics_only=True, spares=0, fork_seed="off")
        try:
            with self._operation(worker):
                failure = None
                try:
                    with draft_mutex(root) if draft else nullcontext():
                        slot = self._launch(pool, worker, row, root, cancel)
                    try:
                        status = self._wait(row["environment_id"], starting=True, cancel=cancel)
                    except CloudEnvBusyError as exc:
                        exc.retry_after = slot.note_refused(exc.retry_after)
                        raise
                    if proxy:
                        from .tailnet_worker import install_proxy

                        install_proxy(self.service, row["environment_id"])
                    slot.note_provisioned(row["created"])
                    row["state"] = "running"
                    self._store(worker, row)
                    return {
                        **status,
                        "worker": worker,
                        "configuration": row.get("configuration", {"source": "owned:draft", "fallback": False}),
                        "lifecycle": lifecycle(row["created"], "running", row["mode"]),
                    }
                except BaseException as exc:
                    failure = exc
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
            if worker not in self.records():
                return None
            if failure is not None:
                row["setup_error"] = getattr(failure, "code", type(failure).__name__)
            return self._stop(worker, row) if run is None else run(self._stop, worker, row)
        except Exception as exc:
            if failure is None:
                raise
            detail = {
                "worker": worker,
                "state": "cleanup_pending",
                "error_code": getattr(exc, "code", type(exc).__name__),
            }
            if isinstance(failure, BridgeError):
                failure.details = {**failure.details, "cleanup": detail}
            else:
                failure.add_note("Lease cleanup remains pending. Run `dot_bridge env gc`.")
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
            if (
                "discard_revision" in row
                and str(exc.rpc_code).upper() in ("5", "NOT_FOUND")
                and exc.status_code in (None, 200, 404)
                and not exc.__cause__
            ):
                return
            raise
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
        row["discard_revision"] = revision
        self._store(worker, row)
        service._call("DISCARD_ONBOARDING", {**request, "expected_revision": revision})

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

    def _observe_lost_create(self, service, row, save):
        # Pin a candidate while we still hold the creation mutex. A later GC must never guess
        # based only on the config name or adopt a replacement draft.
        row["create_ended_at"] = time.time()
        try:
            save()
            observed = self._draft_identity(service.read(row["environment_config_id"]), row)
            if observed:
                row["observed_draft"] = observed
                save()
        except Exception:
            # A failed secondary lookup cannot replace the original create failure.
            return

    def _reconcile_draft(self, worker, row):
        """After the grace period verify absence, or recover the exact draft observed during creation."""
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
        if observed := row.get("observed_draft"):
            if observed != candidate:
                return False
        else:
            # If immediate reads also failed, require a creation timestamp within this exact RPC.
            from .fork_ledger import epoch_of

            created = epoch_of(_field(cfg["draft"], "created_at"))
            ended = epoch_of(row.get("create_ended_at"))
            if created is None or ended is None or not started <= created <= ended <= started + 120:
                return False
            row["observed_draft"] = candidate
        # Use the normal revision-checked discard and verified stop path. Keep this evidence on retry.
        row.update(draft_id=candidate["draft_id"], environment_id=candidate["environment_id"])
        self._store(worker, row)
        return False

    def _stop(self, worker, row):
        from .errors import ThreadNotFoundError

        row["state"] = "cleanup_pending"
        # Some older intent records lack both timestamps. Persist the first
        # observation once so a later GC can honor the full grace period.
        row.setdefault("created", time.time())
        try:
            self._store(worker, row)
            slot = self._reservation(row)
            if slot.released(worker, worker):
                self._store(worker, None)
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
            held = slot.holder()
            if not held or held.get("session") != worker or held.get("worker") != worker:
                if not provisioned:
                    # Nothing was created and the reservation is not ours (any more): only the row is left.
                    self._store(worker, None)
                    return {"worker": worker, "lifecycle": lifecycle(row["created"], "released", row["mode"])}
                raise BridgeError("Lease owner unverified.", code="cleanup_pending")
            if provisioned and not row.get("closed"):
                if row["mode"] == "draft":
                    if row.get("draft_id") or row.get("environment_id"):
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
                row["closed"] = True
                self._store(worker, row)
            status = {}
            if provisioned:
                if not row.get("environment_id"):
                    raise BridgeError("Missing termination target.", code="environment_unverified")
                status = self._wait(row["environment_id"], starting=False)
            with self.lock:
                if slot.release(session=worker, worker=worker, stopped=True, provisioned=provisioned) != "released":
                    raise BridgeError("Slot release unconfirmed.", code="cleanup_pending")
                self._store(worker, None)
        except Exception as exc:
            raise BridgeError(
                "The bridge could not verify termination. Retry dot_bridge env gc.",
                code="cleanup_pending",
                details={"worker": worker, **self._setup_error(row)},
            ) from exc
        return {**status, "worker": worker, "lifecycle": lifecycle(row["created"], "released", row["mode"])}

    @staticmethod
    def _setup_error(row):
        return {"setup_error": row["setup_error"]} if row.get("setup_error") else {}

    def stop(self, worker, *, owner=None, pending_only=False, setup_owner=None):
        try:
            with self._operation(worker):
                row = self.records().get(worker)
                own = row and row.get("owner") == (_sha(owner, 64) if owner is not None else None)
                if pending_only and row:
                    if row.get("setup_owner"):
                        own = setup_owner is not None and row["setup_owner"] == _sha(setup_owner, 64)
                    own = own and row.get("state") == "cleanup_pending"
                if not own:
                    raise BridgeError("This session has no matching lease. Check dot_bridge env gc.", code="unknown_id")
                return {**self._stop(worker, row), **self._setup_error(row)}
        except Timeout as exc:
            raise BridgeError("Environment transition in progress.", code="cleanup_pending") from exc

    def gc(self):
        released, pending, active = [], [], []
        try:
            rows = self.records()
        except BridgeError as exc:
            result = {"released": [], "pending": ["leases"], "active": [], "error_code": exc.code}
            self._check_fork(result, inspect_only=True)
            if "managed_slot" not in result:
                raise
            return result
        for worker in rows:
            try:
                with self._operation(worker):
                    row = self.records().get(worker)
                    if not row:
                        continue
                    if row.get("state") == "running":
                        active.append(worker)
                        continue
                    self._stop(worker, row)
                    released.append(worker)
            except (Timeout, BridgeError, OSError):
                pending.append(worker)
        result = {"released": released, "pending": pending, "active": sorted(active)}
        self._check_fork(result)
        return result

    def _check_fork(self, result, *, inspect_only=False):
        from .worker_plane import reconcile_managed_fork

        status = reconcile_managed_fork(self.home, self.backend, self.asb, inspect_only=inspect_only, diagnose=True)
        if status:
            result["managed_slot"] = status
            if status["state"] != "released" and status["owner_liveness"] != "alive":
                result["pending"].append("managed_fork")


def doctor_environments(home, backend, asb):
    return Environments(home, backend, asb).gc()


def doctor_cleanup(home, args):
    """Keep doctor offline unless the local registry records work to retire."""
    from filelock import Timeout

    from .asb import AsbClient
    from .auth import AuthManager
    from .backend import DotsBackendClient

    try:
        local = getattr(args, "local_only", False)
        try:
            records = Environments(home, None, None).records()
        except BridgeError as exc:
            pending = ["leases"]
            report = {"released": [], "pending": pending, "active": [], "error_code": exc.code}
            local = True
        else:
            pending = [name for name, row in records.items() if row.get("state") != "running"]
            report = {"released": [], "pending": sorted(pending), "active": sorted(records.keys() - set(pending))}
        if args is None:
            return report
        # Account reservations outlive both the registry and the managed gate. Check even a cold profile.
        roots = (home / ".dot_bridge" / "compute", Path.home() / ".dot_bridge" / "compute")
        if (local or not pending) and not any(root.is_dir() for root in roots):
            return report
        auth = AuthManager(home, allow_direct_refresh=args.allow_direct_refresh)
        with DotsBackendClient(auth, base_url=args.base_url) as backend, AsbClient(auth, asb_url=args.asb_url) as asb:
            if local:
                Environments(home, backend, asb)._check_fork(report, inspect_only=True)
                return report
            return doctor_environments(home, backend, asb)
    except (BridgeError, OSError, Timeout) as exc:
        return {"pending": True, "error_code": getattr(exc, "code", "registry_unavailable")}


def executor_preflight(home, backend, asb, *, target=None, worker=None):
    """Return only fixed labels and numeric retry guidance. Never run a probe command."""
    kind = "worker" if worker else CLI_TARGETS.get(target, "managed")

    def result(code=None, delay=0):
        out = {"target": kind, "ready": code is None}
        if code:
            out["error_code"] = code
        if isinstance(delay, (int, float)) and math.isfinite(delay) and delay > 0:
            out["retry_after_s"] = math.ceil(delay)
        return out

    try:
        if kind == "managed":
            from .worker_plane import _parse_registry, managed_reservation_status

            gate = ContainerLock(home)
            if gate.holder():
                return result("cloud_env_busy", 120)
            if left := gate.cooldown_left():
                return result("cloud_env_busy", left)
            registry = WorkerRegistry(home / ".dot_bridge" / "workers")
            try:
                rows = _parse_registry(registry.path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                rows = {}
            busy = managed_reservation_status(home, backend, asb, rows)
            return result("cloud_env_busy", busy["retry_after_s"]) if busy else result()
        if kind == "pc":
            inventory = backend.list_computers(include_cloud=True)
            rows = inventory.get("items", inventory.get("computers", []))
            pcs = [r for r in rows if r.get("kind") == "user"]
            if pcs and not any(r.get("status") == "connected" for r in pcs):
                return result("cloud_env_offline")
            if len([r for r in pcs if r.get("status") == "connected"]) > 1:
                return result("pc_ambiguous")
            computer = next((r for r in pcs if r.get("status") == "connected"), None)
            if not computer:
                return result("environment_not_found")
            env_id = _environment_id(computer)
        else:
            env_id = resolve_target(home, backend, asb, target=target, worker=worker).env_id
        status = EnvService(asb).status(env_id)
        if status.get("failure") == "caas_session_limit_reached":
            return result("cloud_env_busy", 5)
        if (
            status.get("status") == "connected"
            and status.get("phase") in (None, "running")
            and not status.get("failure")
        ):
            return result()
        return result(
            "cloud_env_connecting" if status.get("status") == "connecting" else "cloud_env_offline",
            status.get("retry_after_s"),
        )
    except (BridgeError, Timeout, OSError, AttributeError, TypeError, ValueError) as exc:
        code = getattr(exc, "code", None)
        if code not in {
            "cloud_env_busy",
            "cloud_env_expired",
            "environment_not_found",
            "cloud_env_offline",
            "pc_ambiguous",
            "unknown_id",
            "environment_not_ready",
            "cloud_env_connecting",
        }:
            code = "environment_unverified"
        return result(code, getattr(exc, "retry_after", None))


def add_env_commands(envsub, sub_globals):
    start = envsub.add_parser("start", parents=[sub_globals], help="Start managed compute without a model turn.")
    start.add_argument(
        "--draft", action="store_true", help="Threadless owned-config draft. Stop explicitly with env stop."
    )
    start.add_argument("--proxy", action="store_true", help="Install guest shell proxy and trusted CA settings.")
    check = envsub.add_parser("preflight", parents=[sub_globals], help="Check executor readiness without executing.")
    targets = check.add_mutually_exclusive_group()
    targets.add_argument("--worker")
    targets.add_argument("--target", choices=tuple(CLI_TARGETS))
    stop = envsub.add_parser("stop", parents=[sub_globals], help="Close and verify a standalone environment.")
    stop.add_argument("--worker", required=True, help="Handle returned by env start.")
    envsub.add_parser("gc", parents=[sub_globals], help="Retry unfinished cleanup, preserving running leases.")


def env_command(args, home, backend, asb):
    env = Environments(home, backend, asb)
    if args.env_verb == "start":
        return env.start(draft=args.draft, proxy=args.proxy)
    if args.env_verb == "preflight":
        return executor_preflight(home, backend, asb, target=args.target, worker=args.worker)
    if args.env_verb == "stop":
        return env.stop(args.worker)
    if args.env_verb == "gc":
        return env.gc()
    raise ValidationError("Unknown lifecycle command.")
