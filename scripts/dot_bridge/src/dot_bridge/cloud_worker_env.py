# SPDX-License-Identifier: 0BSD
"""The "dot-bridge cloud worker" Codex Cloud environment config: spec, create, update, read, verify.

Managed-container workers fork onto an environment config. The Orbit base config `asenvcfg_base`
has no setup. This module keeps one private config of the operator's, built from
`scripts/dot_bridge/cloud_worker/`:

* `install_script`: `install.sh` with every payload file (the userland half, the start hook,
  rootbox, the shell environment, the pins, AGENTS.md, the cloud-worker-ops skill and the rootless
  SSH groups helper) embedded as base64 with its SHA-256. The script verifies each file before it
  uses it, and every download against pins.tsv.
* `start_skill`: `start-skill.md`, the session-start instructions the platform gives the agent.
* network unrestricted, private share, provider CAAS, cwd `/workspace`. No secrets: the config
  holds no environment secrets, keys or OAuth values; the bridge injects single-use tailnet keys
  after provisioning (tailnet_worker.py).

The platform does not run the install script itself (measured). `build_snapshot` runs it in an
onboarding environment and snapshots that environment into the config's current version, so each
worker container starts with the result; `bootstrap` runs it in any container as a safety net.
A config is usable when it is owned, ready and its current version is the latest ready version.

`resolve_worker_env_config(asb, home)` is the one read path for which config a worker forks onto:
the env override, then `dot_bridge cloudenv select`, then an overridden wire.json
`cloud.managed_environment_config_id`, then the named config; `asenvcfg_base` is the reported fallback.

Config ids are account-scoped identifiers, not secrets; output shows an 8-character hash unless
asked for the id.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import re
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import CancelledError
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from .distribution import resource
from .errors import AsbRpcError, BridgeError, CloudEnvBusyError, ValidationError
from .registry import process as bridge_env
from .upstream import current_deadline, request_deadline

CONFIG_NAME = "dot-bridge cloud worker"
POOL_PREFIX = "dot-bridge vm-pool"


def worker_config_name(name):
    return name == CONFIG_NAME or (
        isinstance(name, str) and re.fullmatch(r"(?:dot-bridge )?vm-pool [1-9][0-9]*", name) is not None
    )


CONFIG_DESCRIPTION = (
    "dot_bridge managed-container workers: toolchains, a logged-out tailbridge node the bridge joins with "
    "single-use keys, rootbox, skills. No secrets."
)
BASE_CONFIG_ID = "asenvcfg_base"
WORKSPACE_CWD = "/workspace"
PROVIDER = "ENVIRONMENT_PROVIDER_CAAS"
SHARE_PRIVATE = "ENVIRONMENT_SHARE_SETTINGS_PRIVATE"
# Where the cloud agent's harness looks for skills (measured: see cloud_worker/README.md).
SKILL_DIRS: tuple[str, ...] = ("~/.agents/skills",)
ENV_OVERRIDE = "DOT_BRIDGE_CLOUD_ENV_CONFIG"
# The wire.json key (cloud_env.py reads it for the fork); an explicit override pins a config id.
WIRE_KEY = "cloud.managed_environment_config_id"
SELECTION_FILE = "cloud_worker_env.json"
SELECTION_VERSION = 1
SOURCE_DIR = resource("cloud_worker")
READY_STATUS = "ready"
RESOLVE_TTL_S = 300.0
# The rendered install script is stored server-side; keep it well under any plausible field cap.
MAX_SCRIPT_BYTES = 192 * 1024

# Logical name -> RPC (EnvironmentConfigService, decoded from the desktop client's descriptors).
CONFIG_METHODS: dict[str, str] = {
    "LIST": "EnvironmentConfigService/ListConfigs",
    "READ": "EnvironmentConfigService/ReadConfig",
    "CREATE": "EnvironmentConfigService/CreateConfig",
    "UPDATE_DRAFT": "EnvironmentConfigService/UpdateConfigDraft",
    "APPROVE_DRAFT": "EnvironmentConfigService/ApproveConfigDraft",
    "BEGIN_APPROVAL": "EnvironmentConfigService/BeginConfigDraftApproval",
    "COMPLETE_APPROVAL": "EnvironmentConfigService/CompleteConfigDraftApproval",
    "DISCARD_DRAFT": "EnvironmentConfigService/DiscardConfigDraft",
    "READ_OPERATION": "EnvironmentService/ReadEnvironmentOperation",
    "LIST_SKILLS": "EnvironmentService/ListSkills",
    "CREATE_ONBOARDING": "EnvironmentConfigService/CreateOnboardingDraft",
    "READ_ONBOARDING": "EnvironmentConfigService/ReadOnboardingDraft",
    "BEGIN_ONBOARDING_APPROVAL": "EnvironmentConfigService/BeginOnboardingDraftApproval",
    "DISCARD_ONBOARDING": "EnvironmentConfigService/DiscardOnboardingDraft",
    "READ_STATUSES": "EnvironmentService/ReadEnvironmentStatuses",
}

# Payload: (file in cloud_worker/, name in the payload directory, mode). The id helper comes from
# tailnet_worker.ID_HELPER (one source for the bridge and the install).
PAYLOAD_FILES: tuple[tuple[str, str, str], ...] = (
    ("userland.sh", "userland.sh", "755"),
    ("session-start.sh", "session-start.sh", "755"),
    ("rootbox", "rootbox", "755"),
    ("env.sh", "env.sh", "644"),
    ("pins.tsv", "pins.tsv", "644"),
    ("AGENTS.md", "AGENTS.md", "644"),
    ("skills/cloud-worker-ops/SKILL.md", "cloud-worker-ops.md", "644"),
)
PIN_FIELDS = ("name", "version", "url", "sha256", "kind", "member", "only")
PIN_KINDS = frozenset({"bin", "tgz", "txz", "zip", "tree", "script", "rustup", "toolchain", "image"})
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_CONFIG_ID = re.compile(r"^asenvcfg_[A-Za-z0-9_-]{1,120}$")


class CloudEnvConfigError(BridgeError):
    code = "cloud_env_config_error"


def short_hash(value: Any, n: int = 8) -> str:
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:n]


def _field(data: Any, snake: str) -> Any:
    """A response field under its snake_case or camelCase spelling (the server answers snake_case)."""
    if not isinstance(data, dict):
        return None
    if snake in data:
        return data[snake]
    head, *rest = snake.split("_")
    return data.get(head + "".join(p.title() for p in rest))


# --- sources and rendering ---


@dataclass(frozen=True)
class Sources:
    install: str
    start_skill: str
    files: dict[str, tuple[str, str]]  # payload name -> (mode, text)
    pins: list[dict[str, str]]


def _read_text(path: Path) -> str:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise CloudEnvConfigError(f"Missing cloud worker source {path.name} in {path.parent}.") from exc
    text = raw.decode("utf-8")
    # A Windows checkout can carry CRLF; the container runs these with sh.
    text = text.replace("\r\n", "\n")
    if "\r" in text:
        raise CloudEnvConfigError(f"{path.name} holds a bare carriage return.")
    return text


def parse_pins(text: str) -> list[dict[str, str]]:
    """pins.tsv rows by name. Refuses a malformed row: every download needs a version and a SHA-256."""
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        cells = line.split("\t")
        if len(cells) != len(PIN_FIELDS):
            raise CloudEnvConfigError(f"pins.tsv line {n}: {len(cells)} fields, want {len(PIN_FIELDS)}.")
        row = dict(zip(PIN_FIELDS, cells, strict=True))
        if row["name"] in seen:
            raise CloudEnvConfigError(f"pins.tsv line {n}: duplicate {row['name']}.")
        seen.add(row["name"])
        if row["kind"] not in PIN_KINDS:
            raise CloudEnvConfigError(f"pins.tsv line {n}: unknown kind {row['kind']}.")
        if row["only"] not in ("always", "userland"):
            raise CloudEnvConfigError(f"pins.tsv line {n}: `only` must be always or userland.")
        if row["kind"] == "toolchain":
            rows.append(row)
            continue
        row["sha256"] = row["sha256"].removeprefix("PINNED_SHA256=")
        if not _HEX64.fullmatch(row["sha256"]):
            raise CloudEnvConfigError(f"pins.tsv line {n}: {row['name']} has no SHA-256.")
        if row["kind"] == "image":
            rows.append(row)
            continue
        if not row["url"].startswith("https://"):
            raise CloudEnvConfigError(f"pins.tsv line {n}: {row['name']} URL must be https.")
        if row["version"] not in row["url"]:
            raise CloudEnvConfigError(f"pins.tsv line {n}: {row['name']} URL does not carry version {row['version']}.")
        rows.append(row)
    for required in ("tailbridge", "tailbridge-fallback", "rootbox-image"):
        if required not in seen:
            raise CloudEnvConfigError(f"pins.tsv has no {required} row.")
    return rows


def load_sources(source_dir: Path | None = None) -> Sources:
    from .tailnet_worker import ID_HELPER

    base = source_dir or SOURCE_DIR
    files = {name: (mode, _read_text(base / rel)) for rel, name, mode in PAYLOAD_FILES}
    files["id-helper"] = ("644", ID_HELPER)
    return Sources(
        install=_read_text(base / "install.sh"),
        start_skill=_read_text(base / "start-skill.md").strip() + "\n",
        files=files,
        pins=parse_pins(files["pins.tsv"][1]),
    )


def render_install_script(sources: Sources, skill_dirs: tuple[str, ...] = SKILL_DIRS) -> str:
    """install.sh with the payload lines and the skill roots in place."""
    for d in skill_dirs:
        if not re.match(r"^(~|/)[A-Za-z0-9_./-]*$", d) or ".." in d:
            raise ValidationError(f"Skill directory {d!r} is not a plain absolute or ~ path.")
    lines = []
    for name in sorted(sources.files):
        mode, text = sources.files[name]
        data = text.encode("utf-8")
        b64 = base64.b64encode(data).decode("ascii")
        lines.append(f"{name} {mode} {hashlib.sha256(data).hexdigest()} {b64}")
    if (
        sources.install.count("@@PAYLOAD@@") != 1
        or "cw_file @@PAYLOAD@@" not in sources.install
        or sources.install.count("@@SKILL_DIRS@@") != 1
    ):
        raise CloudEnvConfigError("install.sh must hold cw_file @@PAYLOAD@@ and @@SKILL_DIRS@@ exactly once.")
    script = sources.install.replace("@@SKILL_DIRS@@", " ".join(skill_dirs)).replace(
        "@@PAYLOAD@@", "\ncw_file ".join(lines)
    )
    if len(script.encode("utf-8")) > MAX_SCRIPT_BYTES:
        raise CloudEnvConfigError(f"The rendered install script exceeds {MAX_SCRIPT_BYTES} bytes.")
    return script


@dataclass(frozen=True)
class ConfigSpec:
    """The desired state of the config. Holds no secret by construction."""

    install_script: str
    start_skill: str
    name: str = CONFIG_NAME
    description: str = CONFIG_DESCRIPTION
    cwd: str = WORKSPACE_CWD
    # unrestricted (the worker config) or disabled (the offline config network=false workers fork onto).
    network: str = "unrestricted"

    @property
    def fingerprint(self) -> str:
        return content_fingerprint(self.install_script, self.start_skill, self.cwd)

    def create_request(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "provider": PROVIDER,
            "install_script": self.install_script,
            "start_skill": self.start_skill,
            "cwd": self.cwd,
            "network_policy": {self.network: {}},
            # Required by the server even when empty (measured: "CreateConfigRequest.repositories is required").
            "repositories": {"values": []},
            "share_settings": SHARE_PRIVATE,
            # A fixed key per content: a retried create cannot make a second config.
            "idempotency_key": str(uuid.uuid5(uuid.NAMESPACE_URL, self._key_prefix() + self.fingerprint)),
        }

    def _key_prefix(self) -> str:
        if self.network == "unrestricted" and self.name == CONFIG_NAME:
            return "dot-bridge-cloud-worker:"
        return f"dot-bridge-cloud-worker:{self.name}:{self.network}:"

    def draft_patch(self, base_version_id: str | None, expected_revision: int | None) -> dict[str, Any]:
        patch: dict[str, Any] = {
            "install_script": self.install_script,
            "start_skill": self.start_skill,
            "cwd": self.cwd,
            "network_policy": {self.network: {}},
        }
        if base_version_id:
            patch["base_version_id"] = base_version_id
        if expected_revision is not None:
            patch["expected_revision"] = expected_revision
        return patch


def content_fingerprint(install_script: Any, start_skill: Any, cwd: Any) -> str:
    h = hashlib.sha256()
    for part in (install_script, start_skill, cwd):
        h.update(str(part or "").replace("\r\n", "\n").encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()[:16]


def build_spec(source_dir: Path | None = None, skill_dirs: tuple[str, ...] = SKILL_DIRS) -> ConfigSpec:
    sources = load_sources(source_dir)
    return ConfigSpec(install_script=render_install_script(sources, skill_dirs), start_skill=sources.start_skill)


# --- the offline config (network=false) ---

OFFLINE_CONFIG_NAME = "dot-bridge cloud worker (offline)"
OFFLINE_DESCRIPTION = "dot_bridge network=false workers: network disabled, no setup. No secrets."
OFFLINE_ENV_OVERRIDE = "DOT_BRIDGE_CLOUD_ENV_CONFIG_OFFLINE"
OFFLINE_HOW = "run `dot_bridge cloudenv offline create` once"


def offline_spec() -> ConfigSpec:
    """The platform controls proxy injection. ConfigSpec exposes a disabled egress policy
    but no proxy removal switch. CONNECT can return 403 or 200 followed by TLS EOF.
    No install script or start skill is needed for the base image.
    """
    return ConfigSpec(
        install_script="",
        start_skill="",
        name=OFFLINE_CONFIG_NAME,
        description=OFFLINE_DESCRIPTION,
        network="disabled",
    )


def network_of(cfg: dict[str, Any]) -> str | None:
    policy = _field(cfg, "network_policy")
    return next(iter(policy)) if isinstance(policy, dict) and len(policy) == 1 else None


_offline_cache: dict[str, tuple[float, Resolution]] = {}


def resolve_offline(
    asb: Any,
    home: Path,
    *,
    environ: dict[str, str] | None = None,
    clock: Callable[[], float] = time.monotonic,
    use_cache: bool = True,
) -> Resolution:
    """Look up the network-disabled config by name or id.

    Fork admission uses use_cache=False to verify a fresh ReadConfig. Discovery may
    return an explicitly unverified candidate from a summary-only ListConfigs.
    No cached policy can authorize a fork.
    """
    env = bridge_env if environ is None else environ
    choice = (env.get(OFFLINE_ENV_OVERRIDE) or "").strip() or OFFLINE_CONFIG_NAME

    # Never reuse a previous admission. The service can change policy without
    # changing the operator's selection.
    def refuse(why: str, *, needs_setup: bool = False) -> BridgeError:
        return BridgeError(
            f"network=false needs the offline environment config ({why}); {OFFLINE_HOW}. The spawn was refused "
            "rather than run with network.",
            code="network_isolation_unsupported",
            details={"reason": why, "needs_setup": needs_setup and choice == OFFLINE_CONFIG_NAME},
        )

    service = ConfigService(asb)
    try:
        if _CONFIG_ID.match(choice):
            cfg = service.read(choice)
        else:
            matches = service.find_named(choice)
            if len(matches) != 1:
                raise refuse(f"{len(matches)} owned configs named {choice!r}", needs_setup=not matches)
            cfg = matches[0]
            if not use_cache:
                selected = cfg.get("id")
                if not selected:
                    raise refuse("missing config id")
                cfg = service.read(selected)
                if (
                    cfg.get("id") != selected
                    or cfg.get("name") != choice
                    or (
                        _field(matches[0], "version_id")
                        and _field(matches[0], "version_id") != _field(cfg, "version_id")
                    )
                ):
                    raise refuse("the selected config changed")
    except (AsbRpcError, CloudEnvConfigError) as exc:
        raise refuse(f"lookup failed: {exc.code}") from exc
    if _field(cfg, "is_owner") is not True or (_CONFIG_ID.match(choice) and cfg.get("id") != choice):
        raise refuse("config ownership or identity could not be verified")
    if network_of(cfg) != "disabled":
        raise refuse(f"{choice!r} does not have its network disabled")
    if not is_ready(cfg):
        # Older ListConfigs summaries can identify a candidate for display only.
        # Workers and the CLI always request a fresh ReadConfig (use_cache=False).
        if (
            use_cache
            and not _CONFIG_ID.match(choice)
            and _field(cfg, "latest_ready_version_id")
            and not _field(cfg, "status")
            and not _field(cfg, "version_id")
        ):
            return Resolution(str(cfg["id"]), WORKSPACE_CWD, "offline:unverified", "Ready version unverified")
        raise refuse("no current ready version", needs_setup=True)
    return Resolution(
        str(cfg["id"]),
        str(cfg.get("cwd") or WORKSPACE_CWD),
        "offline:named",
        name=cfg.get("name") or OFFLINE_CONFIG_NAME,
        version_id=_field(cfg, "version_id"),
    )


def offline_command(asb: Any, home: Path, action: str, *, show_ids: bool = False) -> tuple[dict[str, Any], int]:
    """`cloudenv offline show|create`: the network-disabled config network=false workers use."""
    service = ConfigService(asb)
    spec = offline_spec()
    if action == "create":
        cfg, _ = ensure_config(asb, home, offline=True, timeout_s=900.0)
        matches = [cfg]
    elif action == "show":
        matches = service.find_named(spec.name)
    else:
        raise ValidationError("cloudenv offline takes show or create.")
    out: dict[str, Any] = {"live": [config_view(c, show_ids=show_ids) for c in matches]}
    try:
        out["resolves_to"] = resolve_offline(asb, home, use_cache=False).public()
        code = 0
    except BridgeError as exc:
        out["error"] = {"code": exc.code, "message": str(exc)}
        code = 1
    return out, code


# --- the service ---


def _values(container: Any) -> list[Any]:
    if isinstance(container, dict):
        container = container.get("values")
    return list(container) if isinstance(container, list) else []


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


LOOKUP_S = 8.0
_lookup_end = ContextVar("cloud_lookup_end", default=None)
_preparing = ContextVar("cloud_preparation", default=None)
_setup_owner = ContextVar("cloud_setup_owner", default=None)
_cleanup_context = ContextVar("cloud_cleanup_context", default=None)
_admitted = ContextVar("cloud_admission", default=None)


def _check_cancelled():
    stop = _preparing.get()
    if stop is None:
        return
    if stop.is_set():
        raise CancelledError
    end = current_deadline()
    if end is not None and time.monotonic() >= end:
        raise BridgeError(
            "Cloud setup reached the startup deadline before admission. Check agent_result with verbose=true.",
            code="turn_timeout",
        )


def _preparation_wait(seconds):
    _check_cancelled()
    end = current_deadline()
    if end is not None:
        seconds = min(seconds, max(0, end - time.monotonic()))
    _preparing.get().wait(seconds)
    _check_cancelled()


def preflight(pool):
    """Read before queueing. The slot holder prepares this selection and the fork rechecks it."""
    result = pool._managed_resolution()
    # A custom pool resolver can report a transport failure as a fallback.
    if (result.detail or "").startswith("lookup failed:"):
        raise CloudEnvConfigError("Cloud configuration lookup failed. Retry the spawn.")
    if (result.name == CONFIG_NAME or result.needs_setup) and _snapshot_pending(pool.home).exists():
        raise CloudEnvConfigError("Snapshot publication pending. Finish `dot_bridge cloudenv update` and retry.")
    return result


def prepare(pool, selection, stop, *, offline, deadline=None, owner=None):
    # Only reuse the admission read in this thread, for the first resolution.
    # After first-use setup, prepare_managed and the fork must both read fresh.
    cleanup = _cleanup_context.set(copy_context())
    token = _admitted.set(selection)
    cancellation = _preparing.set(stop)
    session = _setup_owner.set(owner)
    try:
        with request_deadline(deadline, cancel=stop) if deadline is not None else nullcontext():
            _check_cancelled()
            result = pool.prepare_managed(offline=offline)
            _check_cancelled()
            return result
    finally:
        _cleanup_context.reset(cleanup)
        _setup_owner.reset(session)
        _preparing.reset(cancellation)
        _admitted.reset(token)


@contextmanager
def _setup_lock(path, timeout_s):
    stop = _preparing.get()
    lock = FileLock(str(path))
    if stop is None:
        with lock.acquire(timeout=timeout_s):
            yield
        return
    end = time.monotonic() + min(timeout_s, LOOKUP_S)
    while True:
        _check_cancelled()
        try:
            guard = lock.acquire(timeout=0)
            break
        except Timeout:
            if time.monotonic() >= end:
                raise CloudEnvConfigError("Cloud configuration update in progress. Retry the spawn.") from None
            _preparation_wait(0.1)
    with guard:
        _check_cancelled()
        yield


class ConfigService:
    """EnvironmentConfigService for one profile. Owns no state; every call reads the server."""

    def __init__(
        self, asb: Any, *, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic
    ):
        self.asb = asb
        stop = _preparing.get()
        self.sleep = _preparation_wait if stop is not None else sleep
        self.clock = clock

    def _call(self, name: str, request: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
        _check_cancelled()
        end = _lookup_end.get()
        if end is not None:
            timeout = min(timeout, end - time.monotonic())
            if timeout <= 0:
                raise CloudEnvConfigError("Cloud configuration lookup timed out. Retry the spawn.")
        if _preparing.get() is not None and (deadline := current_deadline()) is not None:
            timeout = min(timeout, max(0, deadline - time.monotonic()))
        res = self.asb.unary(CONFIG_METHODS[name], request, timeout=timeout)
        # The caller must first capture a created draft so its finally block can discard it.
        if name != "CREATE_ONBOARDING":
            _check_cancelled()
        return res if isinstance(res, dict) else {}

    def list(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        cursor = ""
        for _ in range(50):
            req: dict[str, Any] = {"limit": 100}
            if cursor:
                req["cursor"] = cursor
            res = self._call("LIST", req)
            out.extend(c for c in _values(_field(res, "data")) if isinstance(c, dict))
            cursor = str(_field(res, "next_cursor") or "")
            if not cursor:
                return out
        raise CloudEnvConfigError("Cloud configuration listing was incomplete. Retry the lookup.")

    def draft_candidates(self):
        """Only current, private bridge configurations qualify for standalone drafts."""
        spec = build_spec()
        candidates = []
        occupied = False
        for cfg in self.list():
            name = cfg.get("name")
            ident = cfg.get("id")
            if not worker_config_name(name):
                continue
            if isinstance(ident, str) and _CONFIG_ID.fullmatch(ident) and verify(cfg, spec)["ok"]:
                if _field(cfg, "draft"):
                    occupied = True
                    continue
                candidates.append((name != CONFIG_NAME, name, ident))
        if not candidates and occupied:
            raise CloudEnvBusyError("All verified configurations have drafts.", retry_after=120)
        if not candidates:
            raise CloudEnvConfigError("No verified owned worker configuration. Check cloudenv verify or update.")
        return [ident for _, _, ident in sorted(candidates)]

    def find_named(self, name: str = CONFIG_NAME) -> list[dict[str, Any]]:
        """Configs with this exact name that this account owns."""
        return [c for c in self.list() if c.get("name") == name and _field(c, "is_owner") is True]

    def read(self, config_id: str) -> dict[str, Any]:
        res = self._call("READ", {"environment_config_id": config_id})
        cfg = _field(res, "config")
        if not isinstance(cfg, dict):
            raise CloudEnvConfigError("ReadConfig returned no config.")
        return cfg

    def create(self, spec: ConfigSpec) -> dict[str, Any]:
        existing = self.find_named(spec.name)
        if existing:
            raise CloudEnvConfigError(
                f"A config named {spec.name!r} already exists; use `cloudenv update`.", details={"count": len(existing)}
            )
        res = self._call("CREATE", spec.create_request(), timeout=120.0)
        cfg = _field(res, "config")
        if not isinstance(cfg, dict) or not cfg.get("id"):
            raise CloudEnvConfigError("CreateConfig returned no config id.")
        return cfg

    def update(self, config_id: str, spec: ConfigSpec) -> dict[str, Any]:
        """Draft the new content on the live version, then approve it (the approval builds a new version)."""
        cfg = self.read(config_id)
        draft = _field(cfg, "draft") if isinstance(_field(cfg, "draft"), dict) else {}
        base = str(_field(draft, "base_version_id") or _field(cfg, "version_id") or "") or None
        revision = _int(_field(draft, "revision"))
        res = self._call(
            "UPDATE_DRAFT",
            {"environment_config_id": config_id, "update": spec.draft_patch(base, revision)},
            timeout=120.0,
        )
        cfg = _field(res, "config") if isinstance(_field(res, "config"), dict) else self.read(config_id)
        return self.approve(config_id, cfg)

    def approve(self, config_id: str, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        """Approve the pending draft. Tries ApproveConfigDraft, then Begin/Complete (an operation)."""
        cfg = cfg or self.read(config_id)
        draft = _field(cfg, "draft") if isinstance(_field(cfg, "draft"), dict) else {}
        revision = _int(_field(draft, "revision"))
        req: dict[str, Any] = {"environment_config_id": config_id}
        if revision is not None:
            req["expected_revision"] = revision
        try:
            res = self._call("APPROVE_DRAFT", req, timeout=120.0)
            out = _field(res, "config")
            return out if isinstance(out, dict) else self.read(config_id)
        except AsbRpcError as exc:
            first = exc
        try:
            begin = self._call("BEGIN_APPROVAL", {**req, "idempotency_key": str(uuid.uuid4())}, timeout=120.0)
        except AsbRpcError as exc:
            raise CloudEnvConfigError(
                "The draft could not be approved through the API. Approve it in the Codex app "
                "(Settings > Environments > dot-bridge cloud worker).",
                details={"approve": str(first)[:200], "begin": str(exc)[:200]},
            ) from exc
        op = _field(begin, "operation") if isinstance(_field(begin, "operation"), dict) else {}
        op_id = str(op.get("id") or "")
        if op_id:
            self.wait_operation(op_id)
        res = self._call(
            "COMPLETE_APPROVAL", {"environment_config_id": config_id, "operation_id": op_id}, timeout=120.0
        )
        out = _field(res, "config")
        return out if isinstance(out, dict) else self.read(config_id)

    def wait_operation(self, op_id: str, timeout_s: float = 1800.0) -> dict[str, Any]:
        end = self.clock() + timeout_s
        while True:
            op = self._call("READ_OPERATION", {"operation_id": op_id})
            state = str(_field(op, "state") or "")
            if state.endswith("SUCCEEDED"):
                return op
            if state.endswith("FAILED"):
                failure = _field(op, "failure") if isinstance(_field(op, "failure"), dict) else {}
                raise CloudEnvConfigError(
                    "The config build failed.", details={"code": str(failure.get("code") or "unknown")}
                )
            if self.clock() >= end:
                raise CloudEnvConfigError("Timed out waiting for the config build.")
            self.sleep(15.0)

    def wait_ready(self, config_id: str, *, timeout_s: float = 1800.0, interval_s: float = 15.0) -> dict[str, Any]:
        """Poll until the config's current version is ready. Raises on a failed build."""
        end = self.clock() + timeout_s
        while True:
            cfg = self.read(config_id)
            status = str(_field(cfg, "status") or "")
            if is_ready(cfg):
                return cfg
            if status in ("failed", "error"):
                raise CloudEnvConfigError("The config build failed.", details={"status": status})
            if self.clock() >= end:
                raise CloudEnvConfigError("Timed out waiting for a ready config version.", details={"status": status})
            self.sleep(interval_s)


def is_ready(cfg: dict[str, Any]) -> bool:
    """Ready: status ready and the current version is the latest ready one."""
    version = _field(cfg, "version_id")
    ready = _field(cfg, "latest_ready_version_id")
    return str(_field(cfg, "status") or "") == READY_STATUS and bool(ready) and ready == version


def config_view(cfg: dict[str, Any], *, show_ids: bool = False) -> dict[str, Any]:
    """The safe summary of a config: hashes unless show_ids, lengths instead of script bodies."""

    def ident(value: Any) -> Any:
        if not value:
            return None
        return value if show_ids else short_hash(value)

    policy = _field(cfg, "network_policy") if isinstance(_field(cfg, "network_policy"), dict) else {}
    secrets = _values(_field(cfg, "secrets"))
    runtime = _values(_field(cfg, "runtime_requirements"))
    draft = _field(cfg, "draft")
    return {
        "name": cfg.get("name"),
        "id": ident(cfg.get("id")),
        "owner": _field(cfg, "is_owner"),
        "provider": cfg.get("provider"),
        "share": _field(cfg, "share_settings"),
        "status": cfg.get("status"),
        "ready": is_ready(cfg),
        "version": ident(_field(cfg, "version_id")),
        "version_revision": _int(_field(cfg, "version_revision")),
        "latest_ready_version": ident(_field(cfg, "latest_ready_version_id")),
        "cwd": cfg.get("cwd"),
        "network": next(iter(policy), None),
        "install_script_bytes": len(str(_field(cfg, "install_script") or "").encode("utf-8")),
        "start_skill_bytes": len(str(_field(cfg, "start_skill") or "").encode("utf-8")),
        "fingerprint": content_fingerprint(_field(cfg, "install_script"), _field(cfg, "start_skill"), cfg.get("cwd")),
        "secrets": len(secrets),
        "runtime_requirements": len(runtime),
        "draft_pending": isinstance(draft, dict) and bool(draft),
    }


def verify(cfg: dict[str, Any], spec: ConfigSpec) -> dict[str, Any]:
    """Every property the bridge relies on, checked on the live config."""
    view = config_view(cfg)
    checks = {
        "owned": view["owner"] is True,
        "private": view["share"] == SHARE_PRIVATE,
        "provider_caas": view["provider"] == PROVIDER,
        "no_secrets": view["secrets"] == 0 and view["runtime_requirements"] == 0,
        "network_unrestricted": _field(cfg, "network_policy") == {"unrestricted": {}},
        "cwd": view["cwd"] == spec.cwd,
        "content_current": view["fingerprint"] == spec.fingerprint,
        "ready": view["ready"],
    }
    return {"ok": all(checks.values()), "checks": checks, "config": view, "local_fingerprint": spec.fingerprint}


# --- which config a worker forks onto ---


def _selection_path(home: Path) -> Path:
    return home / ".dot_bridge" / SELECTION_FILE


def read_selection(home: Path) -> str | None:
    """The `cloudenv select` choice: a config name, an asenvcfg_ id, or None."""
    try:
        data = json.loads(_selection_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != SELECTION_VERSION:
        return None
    value = data.get("config")
    return value if isinstance(value, str) and value.strip() else None


def write_selection(home: Path, value: str | None) -> Path:
    """Persist the choice (None clears it). Atomic: a temp file in the same directory, then rename."""
    path = _selection_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    if value is None:
        path.unlink(missing_ok=True)
        return path
    value = value.strip()
    if not value or len(value) > 128 or any(ord(c) < 32 for c in value):
        raise ValidationError("A config selection is a config name or an asenvcfg_ id.")
    body = {
        "version": SELECTION_VERSION,
        "config": value,
        "selected_at": dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z"),
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(body, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def _wire_choice() -> str | None:
    """wire.json `cloud.managed_environment_config_id`, only when the operator overrode it: its default
    (asenvcfg_base) means "not chosen" here, so the named config still wins over it."""
    try:
        from . import wire

        active = wire.active()
        if WIRE_KEY not in active.overrides:
            return None
        value = active.value(WIRE_KEY)
    except (ImportError, KeyError):
        return None
    return value if isinstance(value, str) and value.strip() else None


@dataclass(frozen=True)
class Resolution:
    config_id: str
    cwd: str
    source: str
    detail: str | None = None
    # The config's own name when it resolved to a named config (not an id: names are the operator's).
    name: str | None = None
    needs_setup: bool = False
    version_id: str | None = None
    bridge_setup: bool | None = None

    def as_tuple(self) -> tuple[str, str, str]:
        return self.config_id, self.cwd, self.source

    def public(self) -> dict[str, Any]:
        out: dict[str, Any] = {"config": short_hash(self.config_id), "cwd": self.cwd, "source": self.source}
        if self.config_id == BASE_CONFIG_ID:
            out["config"] = BASE_CONFIG_ID
        if self.version_id:
            out["version"] = short_hash(self.version_id)
        if self.name:
            out["name"] = self.name
        if self.bridge_setup is not None:
            out["bridge_setup"] = self.bridge_setup
        if self.detail:
            out["detail"] = self.detail
        return out


_cache_lock = threading.Lock()
_cache: dict[tuple[str, str], tuple[float, Resolution]] = {}


def clear_resolution_cache() -> None:
    with _cache_lock:
        _cache.clear()


def resolve(
    asb: Any,
    home: Path,
    *,
    environ: dict[str, str] | None = None,
    clock: Callable[[], float] = time.monotonic,
    use_cache: bool = True,
) -> Resolution:
    """Which environment config a managed worker forks onto.

    Order: DOT_BRIDGE_CLOUD_ENV_CONFIG, `cloudenv select`, an overridden wire.json
    `cloud.managed_environment_config_id`, then
    the config named CONFIG_NAME. A choice is a config name, an `asenvcfg_` id, or `base`. A name
    resolves to an owned config with a ready version. Explicit selections fail closed.
    The implicit default may report a fallback with its reason in `detail`.
    """
    env = bridge_env if environ is None else environ
    admitted = _admitted.get()
    if admitted is not None:
        _admitted.set(None)
        return admitted
    choice, origin = env.get(ENV_OVERRIDE), "env"
    if not (choice and choice.strip()):
        choice, origin = read_selection(home), "selected"
    if not choice:
        choice, origin = _wire_choice(), "wire"
    if not choice:
        choice, origin = CONFIG_NAME, "default"
    choice = choice.strip()
    key = (str(home), f"{origin}:{choice}")
    now = clock()
    if use_cache:
        with _cache_lock:
            hit = _cache.get(key)
        if hit and now - hit[0] < RESOLVE_TTL_S:
            return hit[1]
    end = time.monotonic() + LOOKUP_S
    token = _lookup_end.set(end)
    try:
        with request_deadline(end):
            res = _resolve_choice(asb, choice, origin)
        if time.monotonic() >= end:
            raise CloudEnvConfigError("Cloud configuration lookup timed out. Retry the spawn.")
        if origin != "default" and res.source == "fallback:base":
            raise CloudEnvConfigError(
                f"Required worker configuration unavailable ({res.detail}). Check cloudenv verify."
            )
        if not use_cache and (res.detail or "").startswith("lookup failed:"):
            raise CloudEnvConfigError("Cloud configuration lookup failed. Retry the spawn.")
    except (CancelledError, CloudEnvConfigError):
        raise
    except Exception as exc:
        # A failed fresh read must never turn into permission to fork on the base config.
        raise CloudEnvConfigError("Cloud configuration lookup failed. Retry the spawn.") from exc
    finally:
        _lookup_end.reset(token)
    with _cache_lock:
        _cache[key] = (now, res)
    return res


def _resolve_choice(asb: Any, choice: str, origin: str) -> Resolution:
    if choice.lower() in ("base", BASE_CONFIG_ID):
        return Resolution(BASE_CONFIG_ID, WORKSPACE_CWD, f"{origin}:base")
    service = ConfigService(asb)
    try:
        if _CONFIG_ID.match(choice):
            cfg = service.read(choice)
        else:
            matches = service.find_named(choice)
            if len(matches) > 1:
                return Resolution(
                    BASE_CONFIG_ID, WORKSPACE_CWD, "fallback:base", f"{len(matches)} configs named {choice!r}"
                )
            if not matches:
                return Resolution(
                    BASE_CONFIG_ID,
                    WORKSPACE_CWD,
                    "fallback:base",
                    f"no owned config named {choice!r}",
                    needs_setup=choice == CONFIG_NAME,
                )
            cfg = matches[0]
    except (AsbRpcError, CloudEnvConfigError) as exc:
        return Resolution(BASE_CONFIG_ID, WORKSPACE_CWD, "fallback:base", f"lookup failed: {exc.code}")
    if (
        _field(cfg, "is_owner") is not True
        or not isinstance(cfg.get("id"), str)
        or not _CONFIG_ID.fullmatch(cfg["id"])
        or (_CONFIG_ID.match(choice) and cfg.get("id") != choice)
    ):
        return Resolution(BASE_CONFIG_ID, WORKSPACE_CWD, "fallback:base", "config ownership or identity unverified")
    if not is_ready(cfg):
        return Resolution(
            BASE_CONFIG_ID,
            WORKSPACE_CWD,
            "fallback:base",
            f"{choice!r} has no ready version",
            needs_setup=choice == CONFIG_NAME,
        )
    name = cfg.get("name")
    if worker_config_name(name):
        checks = verify(cfg, build_spec())["checks"]
        if not checks["content_current"]:
            raise CloudEnvConfigError("Cloud worker config is stale. Run `dot_bridge cloudenv update`.")
        if not all(checks.values()):
            raise CloudEnvConfigError("The named worker config failed verification. Run `dot_bridge cloudenv verify`.")
    return Resolution(
        str(cfg["id"]),
        str(cfg.get("cwd") or WORKSPACE_CWD),
        f"{origin}:named",
        name=str(name)[:120] if isinstance(name, str) and name.strip() else None,
        bridge_setup=worker_config_name(name)
        and "cw_file userland.sh " in str(_field(cfg, "install_script"))
        and bool(_field(cfg, "start_skill")),
    )


def resolve_worker_env_config(asb: Any, home: Path) -> tuple[str, str, str]:
    """(config_id, cwd, source) for a managed worker's fork. `source` is `<origin>:named`,
    `<origin>:base` or `fallback:base`; log `Resolution.public()` for the reason, never the id."""
    return resolve(asb, home).as_tuple()


# --- skills, as the platform sees them ---


def list_skills(asb: Any, env_id: str, cwd: str = WORKSPACE_CWD) -> list[dict[str, str]]:
    """EnvironmentService/ListSkills: what the cloud agent's harness finds in a container."""
    res = asb.unary(CONFIG_METHODS["LIST_SKILLS"], {"environment_id": env_id, "cwd": cwd}, timeout=60.0)
    skills = res.get("skills") if isinstance(res, dict) else None
    out = []
    for s in skills or []:
        if isinstance(s, dict):
            out.append({"name": str(s.get("name") or ""), "path": str(_field(s, "mention_path") or "")})
    return out


# --- `dot_bridge cloudenv` ---


def local_summary(spec: ConfigSpec, sources: Sources | None = None) -> dict[str, Any]:
    sources = sources or load_sources()
    return {
        "name": spec.name,
        "fingerprint": spec.fingerprint,
        "install_script_bytes": len(spec.install_script.encode("utf-8")),
        "start_skill_bytes": len(spec.start_skill.encode("utf-8")),
        "skill_dirs": list(SKILL_DIRS),
        "pins": {r["name"]: r["version"] for r in sources.pins},
        "source_dir": str(SOURCE_DIR),
    }


def _snapshot_pending(home: Path) -> Path:
    return home / ".dot_bridge" / "cloud-snapshot.pending"


def config_readiness(asb: Any, home: Path) -> dict[str, Any]:
    """One read for both default names. Unknown is different from absent."""
    try:
        owned = [c for c in ConfigService(asb).list() if _field(c, "is_owner") is True]
    except Exception as exc:
        return {"managed": None, "offline": None, "error_code": getattr(exc, "code", "lookup_failed")}
    out = {}
    for mode, name in (("managed", CONFIG_NAME), ("offline", OFFLINE_CONFIG_NAME)):
        matches = [c for c in owned if c.get("name") == name]
        ready = len(matches) == 1 and is_ready(matches[0])
        out[mode] = ready and (
            network_of(matches[0]) == "disabled"
            if mode == "offline"
            else not _snapshot_pending(home).exists() and verify(matches[0], build_spec())["ok"]
        )
    return out


def ensure_config(
    asb: Any, home: Path, *, offline: bool = False, wait: bool = True, timeout_s: float = 1800.0
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Single create path for setup, CLI and workers. A ready initial version can still need baking."""
    service = ConfigService(asb)
    name = OFFLINE_CONFIG_NAME if offline else CONFIG_NAME
    pending = _snapshot_pending(home)
    pending.parent.mkdir(parents=True, exist_ok=True)
    try:
        with _setup_lock(pending.parent / "cloud-config.lock", timeout_s):
            matches = service.find_named(name)
            _check_cancelled()
            if len(matches) > 1:
                raise CloudEnvConfigError("Multiple owned configs have the same worker name.")
            if matches:
                cfg = matches[0]
            else:
                spec = offline_spec() if offline else build_spec()
                if not offline:
                    _bind_pending(pending, spec, None)
                cfg = service.create(spec)
                if not offline:
                    _bind_pending(pending, spec, str(cfg["id"]))
            config_id = str(cfg["id"])
            out = {"changed": not matches}
            if wait and not is_ready(cfg):
                cfg = service.wait_ready(config_id, timeout_s=timeout_s)
            if wait and not offline and pending.exists():
                _check_cancelled()
                cfg, out["build"] = _publish(service, config_id, build_spec(), pending, timeout_s)
                out["changed"] = True
            if offline and network_of(cfg) != "disabled":
                raise BridgeError(
                    "The offline config must have networking disabled.", code="network_isolation_unsupported"
                )
            clear_resolution_cache()
            _offline_cache.clear()
            return cfg, out
    except (CloudEnvBusyError, CloudEnvConfigError):
        raise
    except (Timeout, OSError, AsbRpcError, KeyError) as exc:
        cause = getattr(exc, "code", type(exc).__name__)
        cleanup = getattr(exc, "details", {}).get("cleanup")
        action = "Run `dot_bridge env gc`." if cleanup else "Run `dot_bridge cloudenv verify`."
        raise CloudEnvConfigError(
            f"Cloud setup failed ({cause}). {action}",
            details={"cause": cause, **({"cleanup": cleanup} if cleanup else {})},
        ) from exc


def _update_snapshot(asb, service, spec, pending, wait, timeout_s, show_ids):
    from .sessions import _atomic_write_json

    matches = service.find_named(spec.name)
    if len(matches) != 1:
        raise CloudEnvConfigError("Expected exactly one owned cloud worker config.")
    config_id = str(matches[0]["id"])
    cfg = service.read(config_id)
    current = verify(cfg, spec)
    if not current["checks"]["owned"] or cfg.get("id") != config_id:
        raise CloudEnvConfigError("The selected config changed.")
    if not all(current["checks"][k] for k in ("private", "provider_caas", "no_secrets")):
        raise CloudEnvConfigError(
            "The worker config must be private, CAAS and free of secrets or runtime requirements."
        )
    content_matches = current["checks"]["content_current"] and current["checks"]["network_unrestricted"]
    if content_matches and current["checks"]["ready"] and not pending.exists():
        return {"updated": False, "reason": "content already current", "verify": current}
    from .container_lock import ContainerLock, compute_root, draft_mutex

    root = compute_root(pending.parent.parent, asb)
    with draft_mutex(root):
        if ContainerLock.compute(root, config_id).holder():
            raise CloudEnvBusyError("Stop the active draft before updating its configuration.", retry_after=120)
        _atomic_write_json(pending, {"config": config_id, "fingerprint": spec.fingerprint})
        clear_resolution_cache()
        if not content_matches:
            cfg = service.update(config_id, spec)
    out = {"updated": True}
    if wait:
        service.wait_ready(config_id, timeout_s=timeout_s)
        cfg, out["build"] = _publish(service, config_id, spec, pending, timeout_s)
    out.update({"config": config_view(cfg, show_ids=show_ids), "verify": verify(cfg, spec)})
    return out


def _bind_pending(pending: Path, spec: ConfigSpec, config_id: str | None) -> None:
    """Record intent before create. Bind an interrupted create only after a verified read."""
    from .sessions import _atomic_write_json

    intended = {"fingerprint": spec.fingerprint}
    bound = {**intended, "config": config_id} if config_id else intended
    if pending.exists():
        data = pending.read_text(encoding="utf-8")
        try:
            record = json.loads(data) if data else intended
        except ValueError as exc:
            raise CloudEnvConfigError("Unreadable pending cloud update.") from exc
        if record not in (intended, bound):
            raise CloudEnvConfigError("Pending snapshot differs from the live config. Retry cloudenv update.")
    _atomic_write_json(pending, bound)
    clear_resolution_cache()


def _publish(service, config_id, spec, pending, timeout_s):
    """The caller holds cloud-config.lock for the whole publication."""

    def checked():
        cfg = service.read(config_id)
        if cfg.get("id") != config_id or cfg.get("name") != spec.name or not verify(cfg, spec)["ok"]:
            raise CloudEnvConfigError("Snapshot identity or content changed. Check cloudenv verify.")
        return cfg

    checked()
    _bind_pending(pending, spec, config_id)
    _check_cancelled()
    result = build_snapshot(service.asb, config_id, timeout_s=timeout_s)
    cfg = checked()
    expected = {"config": config_id, "fingerprint": spec.fingerprint}
    if json.loads(pending.read_text(encoding="utf-8")) != expected:
        raise CloudEnvConfigError("Pending snapshot changed during publication.")
    pending.unlink()
    clear_resolution_cache()
    return cfg, result


def cloudenv_command(
    asb: Any,
    home: Path,
    verb: str,
    *,
    value: str | int | None = None,
    wait: bool = True,
    timeout_s: float = 1800.0,
    show_ids: bool = False,
) -> tuple[dict[str, Any], int]:
    """show | create | update | build | verify | select. Returns (payload, exit code)."""
    service = ConfigService(asb)
    if verb == "pool":
        from .container_lock import compute_root, draft_mutex

        if type(value) is not int or value < 1:
            raise ValidationError("pool add requires a positive count.")
        warning = "Creates permanent configurations. No upstream DeleteConfig is known."
        root = compute_root(home, asb)
        created = []
        with draft_mutex(root):
            names = {c.get("name") for c in service.list()}
            spec = build_spec()
            number = 2
            for _ in range(value):
                while f"{POOL_PREFIX} {number}" in names:
                    number += 1
                name = f"{POOL_PREFIX} {number}"
                created.append(service.create(replace(spec, name=name)))
                names.add(name)
        if wait:
            for cfg in created:
                ready = service.wait_ready(cfg["id"], timeout_s=timeout_s)
                if (
                    ready.get("id") != cfg["id"]
                    or ready.get("name") != cfg.get("name")
                    or not verify(ready, spec)["ok"]
                ):
                    raise CloudEnvConfigError("Pool configuration failed verification.")
        return {"warning": warning, "created": len(created), "verified": wait}, 0
    if verb == "offline":
        return offline_command(asb, home, value or "show", show_ids=show_ids)
    if verb == "select":
        if not value:
            raise ValidationError("select needs a config name, an asenvcfg_ id, `base` or `default`.")
        path = write_selection(home, None if value.strip().lower() == "default" else value)
        clear_resolution_cache()
        return {"selection": read_selection(home), "file": str(path), "resolves_to": resolve(asb, home).public()}, 0
    spec = build_spec()
    if verb == "show":
        matches = service.find_named(spec.name)
        return {
            "local": local_summary(spec),
            "live": [config_view(c, show_ids=show_ids) for c in matches],
            "resolves_to": resolve(asb, home, use_cache=False).public(),
        }, 0
    if verb in ("update", "build"):
        pending = _snapshot_pending(home)
        try:
            pending.parent.mkdir(parents=True, exist_ok=True)
            with FileLock(str(pending.parent / "cloud-config.lock"), timeout=timeout_s):
                if verb == "build":
                    matches = service.find_named(spec.name)
                    if len(matches) != 1:
                        raise CloudEnvConfigError("Expected exactly one owned cloud worker config.")
                    _, result = _publish(service, str(matches[0]["id"]), spec, pending, timeout_s)
                    return result, 0
                return _update_snapshot(asb, service, spec, pending, wait, timeout_s, show_ids), 0
        except (Timeout, OSError) as exc:
            raise CloudEnvConfigError("Could not record or lock the snapshot update.") from exc
    if verb == "create":
        cfg, out = ensure_config(asb, home, wait=wait, timeout_s=timeout_s)
        out.update({"created": config_view(cfg, show_ids=show_ids), "verify": verify(cfg, spec)})
        return out, 0
    matches = service.find_named(spec.name)
    if len(matches) != 1:
        raise CloudEnvConfigError(
            f"Expected exactly one owned config named {spec.name!r}, found {len(matches)}.",
            details={"count": len(matches)},
        )
    config_id = str(matches[0]["id"])
    if verb == "verify":
        report = verify(service.read(config_id), spec)
        report["publication_pending"] = _snapshot_pending(home).exists()
        # A check like the others, with what to do (GitHub issue 54: ok was false with every check true).
        report.setdefault("checks", {})["snapshot_published"] = not report["publication_pending"]
        if report["publication_pending"]:
            report["action"] = (
                "This snapshot is unfinished. Run `dot_bridge cloudenv update` before using this configuration."
            )
        report["ok"] = report["ok"] and not report["publication_pending"]
        if report["ok"]:
            report["resolves_to"] = resolve(asb, home, use_cache=False).public()
        return report, 0 if report["ok"] else 1
    raise ValidationError(f"Unknown cloudenv verb {verb!r}.")


# --- bridge-side bootstrap ---

BOOTSTRAP_DIR = "$HOME/.local/state/dot-bridge-cloud-worker"
REQUIRED_STEPS = "payload shell-env git tailbridge skills agents-md rg fd jq yq shellcheck ninja cmake soar go rust"
# Validate inside the detached runner before stamping. Old stamps also need
# validation because the wrapper can return success after a failed step.
BOOTSTRAP_START = r"""set -u
d=$HOME/.local/state/dot-bridge-cloud-worker; want=$1
mkdir -p "$d"
check='import json, sys
setup = json.load(open(sys.argv[1]))["setup"]
sys.exit(0 if setup["steps_failed"] == [] and set(sys.argv[2].split()) <= set(setup["steps_ok"]) else 1)'
steps='@STEPS@'
if [ "$(cat "$d/script.sha256" 2>/dev/null)" = "$want" ] &&
   python3 -c "$check" "$d/setup.json" "$steps" 2>/dev/null; then echo STATE=current; exit 0; fi
if [ -f "$d/bootstrap.pid" ] && kill -0 "$(cat "$d/bootstrap.pid")" 2>/dev/null; then echo STATE=running; exit 0; fi
echo "$want  /tmp/dot-bridge-cw-install.sh" | sha256sum -c --quiet >/dev/null 2>&1 || { echo STATE=bad_script; exit 3; }
rm -f "$d/bootstrap.rc" "$d/setup.json" "$d/script.sha256" || exit 1
# A new session: the runner ends this command's session shortly after it returns.
setsid -f sh -c 'echo $$ > "$1/bootstrap.pid"; sh /tmp/dot-bridge-cw-install.sh > "$1/bootstrap.out" 2>&1;
  rc=$?
  if [ "$rc" = 0 ]; then
    python3 -c "$3" "$1/setup.json" "$4" && echo "$2" > "$1/script.sha256" || rc=1
  fi
  echo "$rc" > "$1/bootstrap.rc"' _ "$d" "$want" "$check" "$steps" \
  < /dev/null > /dev/null 2>&1
echo STATE=started
""".replace("@STEPS@", REQUIRED_STEPS)
BOOTSTRAP_POLL = r"""d=$HOME/.local/state/dot-bridge-cloud-worker
if [ -f "$d/bootstrap.rc" ]; then
    echo "RC=$(cat "$d/bootstrap.rc")"; echo FACTS; cat "$d/setup.json" 2>/dev/null
else echo RC=; fi
"""


def bootstrap(
    asb: Any,
    env_id: str,
    *,
    install_script: str | None = None,
    timeout_s: float = 900.0,
    interval_s: float = 15.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Run the config's install script in a managed container, agent-free, and return its facts.

    Measured 2026-12-14: a fork onto the config carries `installScript` in its environment spec, but the
    platform does not run it in the container. The bridge runs it instead, as the container's user, in
    a new session, and polls. Idempotent: a container that already ran this exact script answers
    `current` at once. `install_script` defaults to the script in the environment's own spec."""
    from .cloud_env import EnvService

    env = EnvService(asb)
    if install_script is None:
        spec = asb.unary("EnvironmentService/ReadEnvironmentSpec", {"environment_id": env_id}, timeout=60.0)
        spec = _field(spec, "spec") if isinstance(_field(spec, "spec"), dict) else {}
        install_script = str(_field(spec, "install_script") or "")
    if not install_script:
        raise CloudEnvConfigError("The environment has no install script to run.")
    digest = hashlib.sha256(install_script.encode("utf-8")).hexdigest()
    env.write_file(env_id, "/tmp/dot-bridge-cw-install.sh", install_script.encode("utf-8"))
    res = env.execute(env_id, ["sh", "-c", BOOTSTRAP_START, "cwb", digest], cwd="/tmp", timeout_ms=60_000)
    state = next((ln[6:] for ln in res["stdout"].splitlines() if ln.startswith("STATE=")), "unknown")
    if state == "bad_script":
        raise CloudEnvConfigError("The install script was damaged in transfer.")
    t0 = clock()
    end = t0 + timeout_s
    while True:
        out = env.execute(env_id, ["sh", "-c", BOOTSTRAP_POLL], cwd="/tmp", timeout_ms=30_000)["stdout"]
        rc_line = next((ln[3:] for ln in out.splitlines() if ln.startswith("RC=")), "")
        if rc_line:
            facts: dict[str, Any] = {}
            _, sep, rest = out.partition("FACTS")
            if sep:
                try:
                    facts = json.loads(rest.strip() or "{}")
                except ValueError:
                    facts = {}
            if not isinstance(facts, dict):
                raise CloudEnvConfigError("Invalid cloud worker setup facts.")
            result = {
                "state": "current" if state == "current" else "ran",
                "exit_code": int(rc_line) if rc_line.lstrip("-").isdigit() else None,
                "seconds": round(clock() - t0, 1),
                "setup": facts.get("setup", {}),
                "tailbridge": facts.get("tailbridge", {}),
            }
            _require_setup(result)
            return result
        if clock() >= end:
            raise CloudEnvConfigError("Timed out waiting for the install script.", details={"state": state})
        sleep(interval_s)


def _require_setup(boot):
    setup = boot.get("setup")
    if (
        boot.get("exit_code") != 0
        or not isinstance(setup, dict)
        or setup.get("steps_failed") != []
        or ("steps_ok" not in setup and not isinstance(setup.get("as_root"), bool))
        or (
            "steps_ok" in setup
            and (
                not isinstance(setup["steps_ok"], list)
                or not all(step in setup["steps_ok"] for step in REQUIRED_STEPS.split())
            )
        )
    ):
        raise CloudEnvConfigError("Cloud worker setup failed or returned incomplete facts. Retry the build.")


SESSION_START = r"""PATH=$HOME/.local/bin:$PATH
for tool in pip pytest cmake node uv; do
    if command -v "$tool" >/dev/null 2>&1; then printf 'TOOL=%s\n' "$tool"; fi
done
cw=$HOME/.local/bin/cw-session-start
[ -x "$cw" ] || { echo "SESSION_START=missing"; exit 0; }
status=$("$cw" 2>&1) || { echo "SESSION_START=failed"; exit 1; }
printf '%s\n' "$status" | head -n 12 | cut -c1-160
echo "SESSION_START=done"
"""


def post_provision(
    asb: Any,
    env_id: str,
    *,
    bootstrap_timeout_s: float = 240.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """The bridge's safety net after a managed worker's container provisions (its first turn).

    `bootstrap` (idempotent: about 3 s on a container from the snapshot), then `cw-session-start`, which
    starts the tailnet daemon in a new session with its SOCKS5 and HTTP proxy listeners. Never raises:
    the outcome is a short record (states, exit codes, seconds, the start hook's status lines)."""
    from .cloud_env import EnvService

    t0 = clock()
    out: dict[str, Any] = {}
    try:
        boot = bootstrap(asb, env_id, timeout_s=bootstrap_timeout_s, sleep=sleep, clock=clock)
        out["bootstrap"] = {k: boot.get(k) for k in ("state", "exit_code", "seconds")}
    except BridgeError as exc:
        out["bootstrap"] = {"state": "failed", "error_code": exc.code}
        if "no install script" in str(exc):
            out["bootstrap"]["state"] = "no_install_script"
    try:
        res = EnvService(asb).execute(env_id, ["sh", "-c", SESSION_START], cwd="/tmp", timeout_ms=150_000)
        lines = [ln for ln in str(res.get("stdout") or "").splitlines() if ln.strip()]
        out["tools"] = {tool: f"TOOL={tool}" in lines for tool in ("pip", "pytest", "cmake", "node", "uv")}
        lines = [line for line in lines if not line.startswith("TOOL=")]
        state = "done" if "SESSION_START=done" in lines else "missing" if "SESSION_START=missing" in lines else "failed"
        out["session_start"] = {
            "state": state,
            "exit_code": res.get("exit_code"),
            "status": [ln for ln in lines if not ln.startswith("SESSION_START=")][:12],
        }
    except BridgeError as exc:
        out["session_start"] = {"state": "failed", "error_code": exc.code}
    out["seconds"] = round(clock() - t0, 1)
    return out


def start_skill_text(source_dir: Path | None = None) -> str:
    """The start skill. A fork does not receive the config's start skill (measured), so the bridge can put
    this text in the worker's developer instructions."""
    return load_sources(source_dir).start_skill


# --- snapshot build ---


@contextmanager
def _snapshot_lease(asb, config_id):
    """A snapshot and a standalone draft compete for exactly the same reservation."""
    from .backend import DotsBackendClient
    from .container_lock import compute_root, draft_mutex
    from .env_access import Environments

    if not hasattr(asb, "auth"):
        # Pure transports without a signed-in account have no persistent registry.
        yield None
        return
    home = asb.auth.codex_home
    root = compute_root(home, asb)
    worker = "env-" + uuid.uuid4().hex
    row = dict(mode="draft", created=time.time(), state="starting", account=root.name, create_intent=False)
    if owner := _setup_owner.get():
        row["setup_owner"] = short_hash(owner, 64)
    with DotsBackendClient(asb.auth) as backend:
        manager = Environments(home, backend, asb)
        failure = None
        with manager._operation(worker):
            try:
                with draft_mutex(root):
                    slot = manager._claim(None, worker, row, root, [config_id])
                    service = ConfigService(asb)
                    cfg = service.read(config_id)
                    if _field(cfg, "draft"):
                        raise CloudEnvBusyError("The selected configuration has a draft.", retry_after=120)
                    if cfg.get("id") != config_id or not verify(cfg, build_spec())["ok"]:
                        raise CloudEnvConfigError("Cannot verify the selected snapshot configuration.")
                    try:
                        manager._create(None, row, lambda: manager._store(worker, row))
                    except AsbRpcError as exc:
                        from .asb import rejected_before_commit

                        if rejected_before_commit(exc):
                            row["create_intent"] = False
                        if exc.status_code == 409 and str(exc.rpc_code).upper() in ("10", "ABORTED"):
                            service.read(config_id)
                            raise CloudEnvBusyError(
                                "Draft conflict. Check the selected configuration.", retry_after=5
                            ) from exc
                        if isinstance(exc, CloudEnvBusyError):
                            exc.retry_after = slot.note_refused(exc.retry_after)
                        raise
                try:
                    yield row
                except CloudEnvBusyError as exc:
                    exc.retry_after = slot.note_refused(exc.retry_after)
                    raise
            except BaseException as exc:
                failure = exc
                raise
            finally:
                # A cleanup failure never replaces the error that ended the lease (GitHub issue 54).
                cleanup = _cleanup_context.get()
                manager.settle(worker, row, failure, None if cleanup is None else cleanup.run)


def build_snapshot(asb: Any, config_id: str, *, timeout_s: float = 1800.0, sleep=time.sleep, clock=time.monotonic):
    with _snapshot_lease(asb, config_id) as lease:
        return _build_snapshot(asb, config_id, lease, timeout_s=timeout_s, sleep=sleep, clock=clock)


def _build_snapshot(
    asb: Any,
    config_id: str,
    lease,
    *,
    timeout_s: float = 1800.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Bake the install into a new ready version, so each worker container starts with it.

    Measured 2026-12-14: the platform never runs `install_script` itself for these forks, and a config
    draft cannot take the asynchronous (snapshot) approval without an onboarding environment. The path
    that works: CreateOnboardingDraft (no thread) gives an environment; the bridge runs the install
    script there (`bootstrap`, as the container user); BeginOnboardingDraftApproval snapshots it, and on
    success the config's current version is the snapshot. CompleteOnboardingDraftApproval needs a
    thread and is not called. The build holds the selected configuration's draft slot."""
    service = ConfigService(asb, sleep=sleep, clock=clock)
    before = service.read(config_id)
    res = lease or service._call(
        "CREATE_ONBOARDING", {"environment_config_id": config_id, "start_thread": False}, timeout=180.0
    )
    draft_id, env_id = str(_field(res, "draft_id") or ""), str(_field(res, "environment_id") or "")
    if not draft_id or not env_id:
        raise CloudEnvConfigError("CreateOnboardingDraft returned no draft or environment.")
    t0 = clock()
    published = False
    try:
        from .cloud_env import PHASE_STOPPED, EnvService

        end = t0 + min(900.0, timeout_s)
        environments = EnvService(asb)
        while True:
            _check_cancelled()
            status = environments.status(env_id)
            if status.get("failure") == "caas_session_limit_reached":
                raise CloudEnvBusyError("Cloud session limit reached.")
            if status.get("failure") or status["phase"] in PHASE_STOPPED:
                raise CloudEnvConfigError("The onboarding environment failed to start.")
            if status["status"] == "connected" and status["phase"] == "running":
                break
            if clock() >= end:
                raise CloudEnvConfigError("The onboarding environment never came up.")
            service.sleep(15.0)
        _check_cancelled()
        boot = bootstrap(asb, env_id, sleep=service.sleep, clock=clock)
        _require_setup(boot)
        draft = service._call("READ_ONBOARDING", {"environment_config_id": config_id, "draft_id": draft_id})
        cfg = _field(draft, "config") if isinstance(_field(draft, "config"), dict) else {}
        revision = _int(_field(_field(cfg, "draft") or {}, "revision"))
        req: dict[str, Any] = {
            "environment_config_id": config_id,
            "draft_id": draft_id,
            "idempotency_key": str(uuid.uuid4()),
        }
        if revision is not None:
            req["expected_revision"] = revision
        begin = service._call("BEGIN_ONBOARDING_APPROVAL", req, timeout=180.0)
        op = _field(begin, "operation") if isinstance(_field(begin, "operation"), dict) else {}
        if not op.get("id"):
            raise CloudEnvConfigError("BeginOnboardingDraftApproval returned no operation.")
        service.wait_operation(str(op["id"]), timeout_s=timeout_s)
        after = service.wait_ready(config_id, timeout_s=300.0)
        published = _field(after, "version_id") != _field(before, "version_id")
        if not published:
            raise CloudEnvConfigError("The snapshot operation succeeded but no new version was published.")
        return {
            "published": True,
            "seconds": round(clock() - t0, 1),
            "install": {k: boot.get(k) for k in ("exit_code", "seconds", "setup", "tailbridge")},
            "skipped_root_steps": [] if boot["setup"].get("as_root") else ["apt", "sudo", "profile-d"],
            "config": config_view(after),
        }
    finally:
        if lease is not None:
            lease["closed"] = published
        elif not published:
            # Cleanup remains necessary after a cancelled publication.
            cleanup = _cleanup_context.get()
            call = service._call if cleanup is None else lambda *args: cleanup.run(service._call, *args)
            try:
                draft = call("READ_ONBOARDING", {"environment_config_id": config_id, "draft_id": draft_id})
                cfg = _field(draft, "config") if isinstance(_field(draft, "config"), dict) else {}
                revision = _int(_field(_field(cfg, "draft") or {}, "revision")) or 0
                call(
                    "DISCARD_ONBOARDING",
                    {"environment_config_id": config_id, "draft_id": draft_id, "expected_revision": revision},
                )
            except (AsbRpcError, CloudEnvConfigError):
                pass  # The draft expires with its environment; the failure above is the error that matters.
