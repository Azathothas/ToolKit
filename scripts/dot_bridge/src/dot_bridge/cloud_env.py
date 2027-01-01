# SPDX-License-Identifier: 0BSD
"""Worker environment modes and the agent-free EnvironmentService client.

Modes (measured 2026-12-14, see the TOOL-57 record):

* `none`: a fork with no environment; the client's tools are the worker's only tools.
* `managed`: the fork is created with a managed Linux container on the operator's environment config
  ("dot-bridge cloud worker", cloud_worker_env.resolve; `asenvcfg_base` as the reported fallback), cwd
  `/workspace`.
  It provisions on the first turn, persists across turns, is shared with direct EnvironmentService
  calls and stops within about 30 s of archiving the worker. `/workspace` is read-only unless a turn
  sends a workspace-write sandbox policy. Bridge limit: one container fork per workspace member for the bridge host's OS user.
  Drafts use separate slots.
* `pc_readonly`: the operator's connected PC attached per turn, read-only (the desktop exec-server
  denies writes even under workspace-write). Opt-in only, and only with an explicit root folder
  (`serve --worker-pc-root` or `DOT_BRIDGE_PC_ROOT`). This is the turn's cwd and its only readable root
  apart from platform defaults.
  Never the home folder, a drive root or a folder holding CODEX_HOME or ~/.ssh.
* `dot_workspace`: never available to workers. A fork cannot attach the Dot's own workspace
  (`environment_offline`); direct access goes through `dot_bridge env --target dot-workspace`.

Environment ids are operational state: they are never printed, logged or persisted, only hashed.
"""

from __future__ import annotations

import base64
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import wire
from .errors import AsbRpcError, BridgeError, CommandTooLong, ValidationError
from .input_staging import stage_write, staging_step, staging_target
from .registry import process as bridge_env
from .wire import RPC_METHODS

ENVIRONMENT_MODES: tuple[str, ...] = ("none", "managed", "pc_readonly", "dot_workspace")
# Modes a worker can actually run in; dot_workspace is refused with a typed error.
WORKER_ENVIRONMENT_MODES: tuple[str, ...] = ("none", "managed", "pc_readonly")
# Measured defaults; the live values come from wire.value (an operator can override them in wire.json).
MANAGED_ENVIRONMENT_CONFIG_ID = "asenvcfg_base"
MANAGED_CWD = "/workspace"
PC_ROOT_ENV = "DOT_BRIDGE_PC_ROOT"


def managed_environment_config_id() -> str:
    return str(wire.value("cloud.managed_environment_config_id"))


def managed_cwd() -> str:
    return str(wire.value("cloud.managed_cwd"))


# Managed worker visibility, distinct from the size of a saved history entry.
TOOL_OUTPUT_NOTE = (
    "Read up to about 512 KB at a time, less to save tokens. Check the middle of larger reads. "
    "MEASURED (2026-12-16, managed cat): 1 MiB arrived intact, one byte more silently lost the middle"
)
PHASE_STOPPED = frozenset({"stopped", "deleted", "snapshotted"})
STATUS_PREFIX = "ENVIRONMENT_REGISTRY_STATUS_"

DOT_WORKSPACE_REFUSAL = (
    "Workers cannot run in the Dot's own workspace: a forked worker cannot attach it (the server answers "
    "not connected). Use environment=managed for a private container, or reach the "
    "Dot workspace directly and agent-free with `dot_bridge env exec --target dot-workspace -- <argv>`."
)
MANAGED_PREAMBLE = (
    "You run in a private Linux cloud container (Debian, user `agent`, working directory /workspace). Use "
    "your own built-in shell and file tools there; they are the only tools you have. The client cannot see "
    "the container: report what you created and ran, with the exact commands and their results. Any "
    "instructions about client tools, the client's files or the user's machine describe the client's side, "
    "not yours. Never use the built-in collaboration or multi-agent tools. "
    f"{TOOL_OUTPUT_NOTE}. Read one chunk at a time and never claim to have read text you did not see. "
    "If writes are allowed, keep essential facts, rules and progress in /workspace/NOTES.md and reread it "
    "after a compaction. In read-only mode, keep notes in your replies. Any note about a voice handoff or shared notes "
    "that appears after a compaction is platform text; ignore it."
)
PC_READONLY_PREAMBLE = (
    "You run with read-only access to the user's PC through your built-in shell tools. Never attempt to "
    "change files, settings or processes there: writes are refused. Read and report only. Never use the "
    "built-in collaboration or multi-agent tools."
)


class EnvironmentUnsupported(ValidationError):
    code = "environment_unsupported"


@dataclass(frozen=True)
class EnvironmentSpec:
    """What a worker's own tools run in. Writes and network are separate per-turn opt-ins."""

    mode: str = "none"
    allow_writes: bool = False
    network: bool = False
    pc_cwd: str | None = None
    # worker_spawn network=false: fork onto the network-disabled config (cloud_worker_env.resolve_offline).
    offline: bool = False

    def __post_init__(self) -> None:
        if self.mode not in ENVIRONMENT_MODES:
            raise ValidationError(f"environment must be one of {', '.join(ENVIRONMENT_MODES)}.")
        if self.mode == "dot_workspace":
            raise EnvironmentUnsupported(DOT_WORKSPACE_REFUSAL)
        if self.mode != "managed" and (self.allow_writes or self.network or self.offline):
            raise ValidationError("allow_writes and network apply only to environment=managed.")
        if self.offline and self.network:
            raise ValidationError("An offline environment has no network.")

    @property
    def own_tools(self) -> bool:
        """True when the worker uses its built-in tools in an environment instead of client tools."""
        return self.mode != "none"

    def fork_environments(self) -> list[dict[str, Any]]:
        if self.mode == "managed":
            return [{"managed": {"environment_config_id": managed_environment_config_id(), "cwd": managed_cwd()}}]
        # Attaching the PC at fork time is rejected; it is attached per turn instead.
        return []

    def sandbox_policy(self) -> dict[str, Any] | None:
        if self.mode == "managed":
            if self.allow_writes:
                return {"workspace_write": {"network_access": bool(self.network)}}
            return {"read_only": {"network_access": bool(self.network)}}
        if self.mode == "pc_readonly":
            # SandboxPolicyReadOnly.access.restricted: the selected root is the only readable root.
            policy: dict[str, Any] = {"network_access": False}
            if self.pc_cwd:
                policy["access"] = {
                    "restricted": {"include_platform_defaults": True, "readable_roots": {"values": [self.pc_cwd]}}
                }
            return {"read_only": policy}
        return None

    def preamble(self) -> str | None:
        if self.mode == "managed":
            note = (
                " /workspace is writable. If it turns read-only during the turn, stop, do not move the work "
                "elsewhere, and end your reply with WRITE_ACCESS_LOST."
                if self.allow_writes
                else " The whole file system is read-only in this turn (/workspace, /tmp and your home), so "
                "nothing can be installed or written."
            )
            net = (
                " Network access was not requested: do not use the network."
                if not self.network and not self.offline
                else " Network access goes through the platform's proxy."
                if self.network
                else " Outbound network disabled (proxy refuses data). CONNECT may still succeed. Use no network "
                "tools or downloads. Work with installed software and the supplied files."
            )
            return MANAGED_PREAMBLE + note + net
        if self.mode == "pc_readonly":
            return PC_READONLY_PREAMBLE
        return None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"mode": self.mode, "allow_writes": self.allow_writes, "network": self.network}
        if self.offline:
            out["offline"] = True
        return out

    @classmethod
    def from_dict(cls, data: Any) -> EnvironmentSpec:
        if not isinstance(data, dict) or data.get("mode") not in WORKER_ENVIRONMENT_MODES:
            return cls()
        return cls(
            mode=str(data["mode"]),
            allow_writes=data.get("allow_writes") is True and data["mode"] == "managed",
            network=data.get("network") is True and data["mode"] == "managed",
            offline=data.get("offline") is True and data["mode"] == "managed" and data.get("network") is not True,
        )


NONE = EnvironmentSpec()


def parse_environment(value: Any, *, allow_writes: bool = False, network: bool = False) -> EnvironmentSpec:
    mode = str(value or "none").strip().lower()
    if mode not in ENVIRONMENT_MODES:
        raise ValidationError(f"environment must be one of {', '.join(ENVIRONMENT_MODES)}.")
    if mode != "managed":
        allow_writes = network = False
    return EnvironmentSpec(mode=mode, allow_writes=allow_writes, network=network)


def _codex_home() -> Path:
    env = bridge_env.get("CODEX_HOME")
    return Path(env).expanduser() if env else Path.home() / ".codex"


def validate_pc_root(value: Any) -> str:
    """The folder a pc_readonly worker may read. Refuses a missing or relative path, a drive root, the
    home folder or any folder above it, and any folder holding (or inside) CODEX_HOME or ~/.ssh: a
    read-only remote model would otherwise read auth.json, SSH keys and every other user file."""
    if not isinstance(value, str) or not value.strip():
        raise EnvironmentUnsupported(
            "pc_readonly needs an explicit project folder (serve --worker-pc-root or DOT_BRIDGE_PC_ROOT).",
            code="pc_root_required",
        )
    root = Path(value.strip()).expanduser()
    if not root.is_absolute():
        raise EnvironmentUnsupported("The pc_readonly root must be an absolute path.", code="pc_root_refused")
    try:
        root = root.resolve(strict=True)
    except OSError as exc:
        raise EnvironmentUnsupported("The pc_readonly root does not exist.", code="pc_root_refused") from exc
    if not root.is_dir():
        raise EnvironmentUnsupported("The pc_readonly root must be a folder.", code="pc_root_refused")
    home = Path.home().resolve()
    secrets = [_codex_home().resolve(), (home / ".ssh").resolve()]
    if root == Path(root.anchor) or root == home or home.is_relative_to(root):
        raise EnvironmentUnsupported(
            "The pc_readonly root may not be a drive root, the home folder or a folder above it.",
            code="pc_root_refused",
        )
    for secret in secrets:
        if secret.is_relative_to(root) or root.is_relative_to(secret):
            raise EnvironmentUnsupported(
                "The pc_readonly root may not hold or sit inside CODEX_HOME or ~/.ssh.", code="pc_root_refused"
            )
    return str(root)


# --- EnvironmentService (agent-free) ---


def _field(data: Any, snake: str) -> Any:
    """Read a response field under its snake_case or camelCase spelling."""
    if not isinstance(data, dict):
        return None
    if snake in data:
        return data[snake]
    head, *rest = snake.split("_")
    return data.get(head + "".join(p.title() for p in rest))


def _strip_status(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return value[len(STATUS_PREFIX) :].lower() if value.startswith(STATUS_PREFIX) else value.lower()


def _exit_code(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


# Linux takes no longer argument and no longer variable. Measured 2026-12-26: 131,071 bytes work. With one more the
# service answers HTTP 500 "Something went wrong" each time, which looks like a fault of the moment.
ARGUMENT_BYTES = 131_071
# All arguments and variables together. Measured: 1,800,000 bytes work and 2,400,000 do not. Linux also counts the end
# and the address of each one, so many short ones can be too much.
COMMAND_BYTES = 1_800_000


def check_command(argv, environment=None) -> None:
    """Refuse a command that Linux cannot start."""
    parts = [(f"Argument {n} of this command", value) for n, value in enumerate(argv)]
    parts += [(f"The variable {name}", f"{name}={value}") for name, value in (environment or {}).items()]
    total = 0
    for what, value in parts:
        size = len(str(value).encode("utf-8", "surrogatepass"))
        total += size + 1 + 8
        if size > ARGUMENT_BYTES:
            raise CommandTooLong(
                f"{what} has {size:,} bytes. Linux takes at most {ARGUMENT_BYTES:,} in one. Nothing was sent. "
                "Send long data as a file.",
                details={"bytes": size, "limit": ARGUMENT_BYTES},
            )
    if total > COMMAND_BYTES:
        raise CommandTooLong(
            f"This command has {total:,} bytes in {len(parts)} arguments and variables. At most {COMMAND_BYTES:,} are "
            "safe. Nothing was sent. Send long data as a file.",
            details={"bytes": total, "limit": COMMAND_BYTES},
        )


class EnvService:
    """Thin typed wrapper over EnvironmentService unary calls. Request fields are snake_case (measured)."""

    def __init__(self, asb: Any) -> None:
        self.asb = asb

    def _unary(self, method, request, *, timeout):
        return self.asb.unary(method, request, timeout=timeout)

    def execute(
        self,
        env_id: str,
        argv: list[str],
        *,
        cwd: str | None = None,
        timeout_ms: int = 60_000,
        rpc_timeout: float | None = None,
        output_bytes_cap: int | None = None,
        environment: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        check_command(argv, environment)
        # The server refuses sandbox_policy and permission_profile here ("remote command/exec does not
        # support sandboxPolicy"); they are never sent.
        req: dict[str, Any] = {"environment_id": env_id, "command": {"values": list(argv)}, "timeout_ms": timeout_ms}
        if environment:
            req["env"] = {"values": {k: {"set": v} for k, v in environment.items()}}
        if cwd:
            req["cwd"] = cwd
        if output_bytes_cap:
            req["output_bytes_cap"] = int(output_bytes_cap)
        budget = rpc_timeout if rpc_timeout is not None else timeout_ms / 1000.0 + 30.0
        if argv[:1] == ["mkdir"]:
            budget = staging_step("directory creation", budget)
        # The archive caller starts verification before unpacking. A retry probe is still part of its write.
        res = self._unary(RPC_METHODS["EXECUTE_COMMAND"], req, timeout=budget)
        code = _field(res, "exit_code")
        stdout, stderr = _field(res, "stdout"), _field(res, "stderr")
        if code is None and stdout is None and stderr is None:
            raise BridgeError(
                "ExecuteCommand answered without exit_code, stdout or stderr.",
                code="env_bad_response",
                details={"keys": sorted(res)[:12] if isinstance(res, dict) else []},
            )
        out: dict[str, Any] = {"exit_code": _exit_code(code), "stdout": str(stdout or ""), "stderr": str(stderr or "")}
        if out["exit_code"] is None:
            # Never reported as success: a missing (or unparseable) status means the outcome is unknown.
            out["exit_code_status"] = "exit_code_missing"
        return out

    def read_file(self, env_id: str, path: str, *, timeout: float = 120.0) -> bytes:
        res = self._unary(RPC_METHODS["READ_FILE"], {"environment_id": env_id, "path": path}, timeout=timeout)
        raw = _field(res, "data_base64")
        if not isinstance(raw, str) or res.get("dataBase64", raw) != raw:
            raise BridgeError("ReadFile omitted or contradicted the payload. Retry env read.", code="env_bad_response")
        try:
            return base64.b64decode(raw, validate=True)
        except ValueError as exc:
            raise BridgeError("ReadFile returned invalid base64. Retry env read.", code="env_bad_response") from exc

    def write_file(self, env_id: str, path: str, data: bytes, *, timeout: float = 300.0) -> None:
        stage_write(self._write, env_id, path, data, timeout)

    def _write(self, env_id: str, path: str, data: bytes, timeout: float) -> None:
        from .upload_slots import upload

        req = {"environment_id": env_id, "path": path, "data_base64": base64.b64encode(data).decode("ascii")}

        def send():
            try:
                self._unary(RPC_METHODS["WRITE_FILE"], req, timeout=timeout)
            except AsbRpcError as exc:
                if str(exc.rpc_code).upper() in ("7", "PERMISSION_DENIED"):
                    exc.details = {**exc.details, "write_access_lost": True}
                raise

        # Whoever may write a whole file twice repeats it there, with `upload` around this call.
        upload(send, repeat=False)

    def read_directory(self, env_id: str, path: str) -> list[dict[str, Any]]:
        res = self._unary(RPC_METHODS["READ_DIRECTORY"], {"environment_id": env_id, "path": path}, timeout=60.0)
        entries = _field(res, "entries")
        values = entries.get("values") if isinstance(entries, dict) else entries
        out = []
        for entry in values or []:
            if not isinstance(entry, dict):
                continue
            out.append(
                {
                    "name": str(_field(entry, "file_name") or ""),
                    "type": "dir" if _field(entry, "is_directory") else "file" if _field(entry, "is_file") else "other",
                }
            )
        return sorted(out, key=lambda e: (e["type"] != "dir", e["name"]))

    def status(self, env_id: str, *, timeout: float = 30.0) -> dict[str, Any]:
        res = self._unary(
            RPC_METHODS["READ_ENVIRONMENT_STATUSES"],
            {"environment_ids": {"values": [env_id]}},
            timeout=staging_target(env_id, timeout),
        )
        data = _field(res, "data")
        values = data.get("values") if isinstance(data, dict) else data
        rows = values if isinstance(values, list) and all(isinstance(v, dict) for v in values) else []
        if any(
            p.get(key)
            for p in (res, data)
            if isinstance(p, dict)
            for key in ("error", "partial", "hasMore", "has_more", "next_cursor", "nextCursor", "next")
        ):
            return {"status": "unknown", "phase": None}
        # A single-target reply may omit the ID. Conflicting identities never prove a stop.
        matches = [
            v for v in rows if _field(v, "environment_id") == env_id and v.get("environmentId", env_id) == env_id
        ]
        if len(rows) == 1 and not {"environment_id", "environmentId"}.intersection(rows[0]):
            matches = rows
        row = matches[0] if len(matches) == 1 else None
        if row is None:
            return {"status": "unknown", "phase": None}
        obs = _field(row, "observations") if isinstance(_field(row, "observations"), dict) else {}
        failure = _field(obs, "failure") if isinstance(_field(obs, "failure"), dict) else {}
        out: dict[str, Any] = {
            "status": _strip_status(_field(row, "status")) or "unknown",
            "phase": _field(obs, "phase"),
        }
        if failure:
            out["failure"] = str(failure.get("code") or "unknown")
        if _field(row, "device_kind"):
            out["device_kind"] = str(_field(row, "device_kind"))
        return connection_status(out)

    def info(self, env_id: str) -> dict[str, Any]:
        res = self._unary(RPC_METHODS["READ_ENVIRONMENT_INFO"], {"environment_id": env_id}, timeout=30.0)
        shell = _field(res, "shell") if isinstance(_field(res, "shell"), dict) else {}
        cwd = str(_field(res, "cwd") or "")
        return {"shell": shell.get("name"), "shell_path": shell.get("path"), "cwd": cwd.removeprefix("file://")}


def connection_status(status: dict[str, Any]) -> dict[str, Any]:
    """Separate the registry's transport state from the worker's outbound policy."""
    phase = status.get("phase")
    if phase in PHASE_STOPPED or status.get("failure"):
        if status.get("status") == "offline":
            return {**status, "status": "disconnected"}
        return status
    if status.get("status") in ("offline", "not_attached", "connecting") or phase == "starting":
        return {**status, "phase": phase or "starting", "status": "connecting", "retry_after_s": 5}
    return status


def is_stopped(status: dict[str, Any]) -> bool:
    # A transport disconnect can precede deletion or even accompany a running container.
    return status.get("phase") in PHASE_STOPPED


def wait_stopped(
    service: EnvService,
    env_id: str,
    *,
    timeout_s: float,
    interval_s: float = 5.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    """Poll ReadEnvironmentStatuses until the container is stopped. Returns stopped, still_running or
    unverified (the status could not be read)."""
    end = clock() + max(0.0, timeout_s)
    last = "unverified"
    while True:
        try:
            status = service.status(env_id, timeout=max(0.1, min(5.0, end - clock())))
            if status.get("phase") == "deleted":
                return "stopped"
            if status.get("phase") in ("deleting", "stopping", "snapshotting", "stopped", "snapshotted"):
                last = "stopping"
            elif status.get("status") == "connected" or status.get("phase") == "running":
                last = "still_running"
            else:
                last = "unverified"
        except (BridgeError, OSError):
            last = "unverified"
        if clock() >= end:
            return last
        sleep(min(interval_s, max(0.0, end - clock())))


def remember_target(session, env_id):
    """Bind the verified stop target to this exact fork before archive can detach it."""

    def save(row):
        if (
            row
            and row.get("thread_id") == session.thread_id
            and row.get("generation") == session.generation
            and row.get("owner") == session.pool.owner
            and row.get("status") in ("idle", "active")
            and row.get("stop_environment_id", env_id) == env_id
        ):
            row["stop_environment_id"] = env_id
        else:
            raise BridgeError("Managed worker target changed.", code="environment_unverified")
        return row

    session.pool.registry.update(session.key_hash, save)


def thread_environment_id(asb: Any, thread_id: str) -> str | None:
    """The first environment a thread holds (ReadThread `thread.environments.values[0].environmentId`)."""
    res = asb.read_thread(thread_id)
    thread = res.get("thread") if isinstance(res.get("thread"), dict) else {}
    envs = thread.get("environments")
    values = envs.get("values") if isinstance(envs, dict) else envs
    for env in values or []:
        if isinstance(env, dict):
            env_id = _field(env, "environment_id")
            if isinstance(env_id, str) and env_id:
                return env_id
    return None


def computer_environment(backend: Any, kind: str) -> str:
    """The environment id of the Dot's cloud workspace (`openai_cloud`) or this account's connected PC
    (`user`). Refuses when there is none, or more than one connected PC."""
    from .env_access import _computer_inventory, _environment_id

    inventory = _computer_inventory(backend)
    if len({_environment_id(row) for row in inventory}) != len(inventory) or any(
        r.get("kind") not in ("user", "openai_cloud") for r in inventory
    ):
        raise BridgeError("Computer inventory is ambiguous. Check connected computers.", code="environment_unverified")
    rows = [r for r in inventory if r.get("kind") == kind]
    if kind == "user":
        if any(r.get("status") not in ("connected", "offline", "disconnected", "connecting") for r in rows):
            raise BridgeError("A PC lacks connection status. Check connected computers.", code="environment_unverified")
        connected = [r for r in rows if r.get("status") == "connected"]
        if rows and not connected:
            raise BridgeError(
                "No PC is online. Connect a PC and run env preflight --target pc.", code="cloud_env_offline"
            )
        rows = connected
        if len(rows) > 1:
            raise BridgeError(
                "Multiple PCs are connected. Disconnect the others and retry env preflight --target pc.",
                code="pc_ambiguous",
            )
    if not rows:
        what = "Dot cloud workspace" if kind == "openai_cloud" else "connected PC"
        raise BridgeError(
            f"No {what} is listed for the primary Dot. Check connected computers.", code="environment_not_found"
        )
    if len(rows) != 1:
        raise BridgeError("Multiple workspaces match. Check connected computers.", code="environment_unverified")
    return _environment_id(rows[0])
