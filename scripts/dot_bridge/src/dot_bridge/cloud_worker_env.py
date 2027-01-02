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
the env override, then `dot_bridge configuration select`, then an overridden wire.json
`cloud.managed_environment_config_id`, then the named config; `asenvcfg_base` is the reported fallback.

Config ids are account-scoped identifiers, not secrets; output shows an 8-character hash unless
asked for the id.
"""

from __future__ import annotations

import base64
import datetime as dt
import gzip
import hashlib
import json
import math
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

import httpx
from filelock import Timeout

from . import wire
from .cache import remember
from .profile_locks import FileLock
from .profile_paths import make_directory
from .distribution import resource
from .errors import AsbRpcError, BridgeError, CloudEnvBusyError, PolicyRefusal, ValidationError, redact_text
from .fileio import JOURNAL_ATTEMPTS, atomic_write_text, read_shared, retry_sharing_violation
from .install_mcp import launcher_command
from .registry import process as bridge_env
from .upstream import current_deadline, own_deadline, request_deadline
from .wire import CONFIG_ID as _CONFIG_ID

IMAGE_MINUTES = "2 to 4"
COMPUTE_IMAGE_MINUTES = "6 to 10"  # 390 to 450 s for one alone, measured 2026-12-27.
IMAGE_S, COMPUTE_IMAGE_S = 180, 450  # One build, for the likely time of a wait.
# The wait for another build has its own limit. The limit of a build (--timeout) begins when it is its turn.
LINE_WAIT_S = 4 * 3600
SETTLE_S = 180  # For the end of the helper machine of a build that was stopped, after the time of the build is over.
CLEANUP_LOOKS_S = (3, 6, 12, 24)  # Pauses before the looks at the helper machine of a finished build.
CLEANUP_BUDGET_S = 60
CREATE_ATTEMPTS = 20  # Deleted configurations of one name and setup that the service still remembers.
CONFIG_NAME = "dot-bridge cloud worker"
# The setup of each release in release order: build_spec().fingerprint of its tag. test_setup_recipe.py checks the tags.
# A configuration with one of them is usable. Never remove an entry, because existing configurations keep their setup.
RELEASE_FINGERPRINTS = {
    "dot-bridge-v0.1.0": "ff312a0c540d1345",
    "dot-bridge-v0.1.1": "ff312a0c540d1345",
    "dot-bridge-v0.1.2": "ff312a0c540d1345",
    "dot-bridge-v0.1.3": "ff312a0c540d1345",
    "dot-bridge-v0.1.4": "ff312a0c540d1345",
    "dot-bridge-v0.1.5": "ff312a0c540d1345",
    "dot-bridge-v0.1.6": "c19e5318c8884ae1",
    "dot-bridge-v0.1.7": "c19e5318c8884ae1",
    "dot-bridge-v0.1.8": "c19e5318c8884ae1",
    "dot-bridge-v0.1.9": "c19e5318c8884ae1",
    "dot-bridge-v0.1.10": "c19e5318c8884ae1",
    "dot-bridge-v0.1.11": "c19e5318c8884ae1",
    "dot-bridge-v0.1.12": "c19e5318c8884ae1",
    "dot-bridge-v0.1.13": "c19e5318c8884ae1",
    "dot-bridge-v0.1.14": "c19e5318c8884ae1",
    "dot-bridge-v0.1.15": "c19e5318c8884ae1",
    "dot-bridge-v0.1.16": "c19e5318c8884ae1",
    "dot-bridge-v0.1.17": "c19e5318c8884ae1",
    "dot-bridge-v0.1.18": "b5cb550aeb6eeb3f",
    "dot-bridge-v0.1.19": "c19e5318c8884ae1",
    "dot-bridge-v0.1.20": "c19e5318c8884ae1",
    "dot-bridge-v0.2.0": "8d98c7cef4186930",
    "dot-bridge-v0.2.1": "8d98c7cef4186930",
    "dot-bridge-v0.2.2": "8d98c7cef4186930",
    "dot-bridge-v0.2.3": "8d98c7cef4186930",
    "dot-bridge-v0.2.4": "8d98c7cef4186930",
    "dot-bridge-v0.2.5": "8d98c7cef4186930",
    "dot-bridge-v0.2.6": "8d98c7cef4186930",
    "dot-bridge-v0.2.7": "8d98c7cef4186930",
}
# A new setup cannot be used by the releases before it, so it closes the way back for each configuration that gets it.
# Name the version that changes the setup on purpose and the reason. Otherwise test_setup_recipe.py refuses the change.
SETUP_CHANGE = ("0.2.0", "Leased machines need the login service, the relay and the tool manifest in the container.")
# Setups of the compute line that were never in a release.
PREVIOUS_COMPUTE_RECIPES = {"0e710a0dc3fe2c79", "5ab53c9723a4f562", "a13ab2fa47e37a98", "db0e0c3a10a48da0"}
# Full install-script hash, release fingerprint and executable digest for bound leases.
# The current manifest verifier accepts the manifests of these releases.
BOUND_RECIPES = {
    "91b89a88feb6ebf780c6a1cd9c73a81f438762188d1f7f5ea6f7a1dafba8819d": (  # PinnedSha256
        "37efd82c62f0ab8d",
        "ab9b36750607acc1c33fed4d451a2de1446ceb87a0c47b43bb5acd9e489dc875",  # PinnedSha256
    ),
    "4e527ee30173d3684e0ba66c27b5846f7e0013b467501a089ba68e5eafa575f0": (  # PinnedSha256
        "8025bc5231d5c5e3",
        "ab9b36750607acc1c33fed4d451a2de1446ceb87a0c47b43bb5acd9e489dc875",  # PinnedSha256
    ),
    "2e057bba32baa4b304f9dc5d6bc4a140076020816e82ef6c04351974cfb059e9": (  # PinnedSha256
        "47a3a4482a64697d",
        "6f8236cd2aa8444998e74679b2defeffd6a5b5905d4a8a39f07a08d70cc5830a",  # PinnedSha256
    ),
    "0e863d2e6c9bee1350848fdc827c306566ae7447a6a019814c91295c57aeee16": (  # PinnedSha256
        "ef6772bb9b7f23bc",
        "8294bf522806f1d91618bf6802ac6f8c29b50b14ca13192ab8d068ca800e3c19",  # PinnedSha256
    ),
    "37799a81b34f5766d121f3e564aa2b86d8827be551650a6680e107014177ae97": (  # PinnedSha256
        "db281d7dadd0fcb8",
        "6f8236cd2aa8444998e74679b2defeffd6a5b5905d4a8a39f07a08d70cc5830a",  # PinnedSha256
    ),
    "c2675f21eb0b158666ef42e9158e0c62e3fc44a82bbc8b02cab72e28f61770d7": (  # PinnedSha256
        "e761c460f83a9dc8",
        "e14256189186b3350cd1f1130d78e510c4524ecd34d572053d3dbd857cfdc474",  # PinnedSha256
    ),
    "439ae5ed642379ac1934184060fc118d07f144b316759f94a4a5a4774e3087ce": (  # PinnedSha256
        "a0baf7ad9107bba3",
        "16d141457243208c1b5fbda008f2c9548a2d97c6ca7114fbfd2e145909a7cc5a",  # PinnedSha256
    ),
    "09317250ab8f22848b78d3093a80e179ef73ec1edb11218f32bc52e8d5345430": (  # PinnedSha256
        "cfea1852d9dc70d3",
        "ab9b36750607acc1c33fed4d451a2de1446ceb87a0c47b43bb5acd9e489dc875",  # PinnedSha256
    ),
}
PREVIOUS_COMPUTE_RECIPES.update(fingerprint for fingerprint, _ in BOUND_RECIPES.values())
POOL_PREFIX = "dot-bridge vm-pool"


# compute up bakes and allocates only from its own private configuration(s). Released bridges fork managed
# workers and drafts onto CONFIG_NAME, so compute never creates, updates or allocates on that name.
COMPUTE_CONFIG_NAME = "dot-bridge compute"


def compute_config_name(name):
    return isinstance(name, str) and re.fullmatch(r"dot-bridge compute(?: [1-9][0-9]{0,3})?", name) is not None


def named_config_target(name):
    """The one guard for every named configuration path (configuration create/update/verify --compute-configuration,
    compute
    allocation and bakes). Only compute's own configuration may be named; the shared worker, offline and pool
    configurations are refused before any service call."""
    return require_compute_config(name)


def require_compute_config(name):
    if not compute_config_name(name) or worker_config_name(name) or name == OFFLINE_CONFIG_NAME:
        raise ValidationError(
            f"compute uses its own configuration ({COMPUTE_CONFIG_NAME!r} or '{COMPUTE_CONFIG_NAME} N'), "
            "never the shared worker configuration."
        )
    return name


def worker_config_name(name):
    return name == CONFIG_NAME or (
        isinstance(name, str) and re.fullmatch(r"(?:dot-bridge )?vm-pool [1-9][0-9]*", name) is not None
    )


def numbered_config_name(name):
    return worker_config_name(name) and name != CONFIG_NAME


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
    "COMPLETE_ONBOARDING_APPROVAL": "EnvironmentConfigService/CompleteOnboardingDraftApproval",
    "DISCARD_ONBOARDING": "EnvironmentConfigService/DiscardOnboardingDraft",
    "READ_STATUSES": "EnvironmentService/ReadEnvironmentStatuses",
}

# Payload: (file in cloud_worker/, name in the payload directory, mode). The id helper comes from
# tailnet_worker.ID_HELPER (one source for the bridge and the install).
PAYLOAD_FILES: tuple[tuple[str, str, str], ...] = (
    ("lease-sshd.py", "lease-sshd.py", "644"),
    ("lease-sshd.conf", "lease-sshd.conf", "644"),
    ("relay/main.go", "main.go", "644"),
    ("relay/session.go", "session.go", "644"),
    ("relay/ws_dial.go", "ws_dial.go", "644"),
    ("relay/go.mod", "go.mod", "644"),
    ("relay/build.sh", "build-relay.sh", "644"),
    ("relay/dbrelay.sha256", "dbrelay.sha256", "644"),
    ("compute-manifest.py", "compute-manifest.py", "644"),
    ("isolate.sh", "isolate.sh", "644"),
    ("compute-packages.tsv", "compute-packages.tsv", "644"),
    ("userland.sh", "userland.sh", "755"),
    ("session-start.sh", "session-start.sh", "755"),
    ("rootbox", "rootbox", "755"),
    ("env.sh", "env.sh", "644"),
    ("pins.tsv", "pins.tsv", "644"),
    ("AGENTS.md", "AGENTS.md", "644"),
    ("skills/cloud-worker-ops/SKILL.md", "cloud-worker-ops.md", "644"),
)
# The largest text goes packed into the script, to stay within MAX_SCRIPT_BYTES. Two builds of zlib pack the same text
# into different bytes, so each computer would make another setup. The packed text is therefore a source file too.
PACKED_FILES = {"session.go": "relay/session.go.gz.b64"}
PIN_FIELDS = ("name", "version", "url", "sha256", "kind", "member", "only")
PIN_KINDS = frozenset({"bin", "tgz", "txz", "zip", "tree", "script", "rustup", "toolchain", "image"})
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _valid_id(ident):
    return isinstance(ident, str) and ident != BASE_CONFIG_ID and bool(_CONFIG_ID.fullmatch(ident))


def _identity_error(cfg, expected=None):
    ident = cfg.get("id")
    if not _valid_id(ident):
        return "invalid config ID format"
    if expected is not None and ident != expected:
        return "config ID mismatch"
    if _field(cfg, "is_owner") is not True:
        return "config ownership unverified"
    return None


def _by_id(choice):
    if _CONFIG_ID.fullmatch(choice):
        return True
    if "~asenvcfg_" in choice or choice.startswith("asenvcfg_"):
        raise CloudEnvConfigError("Invalid config ID format. Run dot_bridge configuration show.")
    return False


class CloudEnvConfigError(BridgeError):
    code = "cloud_env_config_error"

    @property
    def recovery(self):
        return name_update_calls(
            super().recovery, getattr(self, "config_name", None), getattr(self, "profile_home", None)
        )


class CloudEnvConfigTimeout(CloudEnvConfigError):
    local_deadline = True


class _PublicationJournalPending(CloudEnvConfigError):
    """Publication is recorded but the final journal unlink must be resumed."""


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
    packed: dict[str, str]  # payload name -> its text as gzip and base64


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
        if row["name"] == "podportal" and (row["version"], row["url"], row["sha256"]) == ("-", "-", "-"):
            rows.append(row)  # The open pin: see pins.tsv.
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


def portal_pin() -> str | None:
    """The SHA-256 of podportal, or None while its pin is open and dbrelay serves the portal."""
    row = next((r for r in parse_pins(_read_text(SOURCE_DIR / "pins.tsv")) if r["name"] == "podportal"), None)
    return row["sha256"] if row and row["sha256"] != "-" else None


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
        packed={name: "".join(_read_text(base / rel).split()) for name, rel in PACKED_FILES.items()},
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
        if packed := sources.packed.get(name):
            if gzip.decompress(base64.b64decode(packed)) != data:
                raise CloudEnvConfigError(f"The packed text of {name} is not its source. Run tools/pack_payload.py.")
            b64 = "gz:" + packed
        else:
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

    def create_request(self, attempt: int = 0) -> dict[str, Any]:
        # Attempt 0 has the key of all releases. The next ones are as fixed as the first.
        key = self._key_prefix() + self.fingerprint + (f":{attempt}" if attempt else "")
        return {
            "name": self.name,
            "description": self.description,
            "provider": PROVIDER,
            "install_script": self.install_script,
            "start_skill": self.start_skill,
            "cwd": self.cwd,
            **self.portal_fields(),
            "network_policy": {self.network: {}},
            # Required by the server even when empty (measured: "CreateConfigRequest.repositories is required").
            "repositories": {"values": []},
            "share_settings": SHARE_PRIVATE,
            # A fixed key per content: a retried create cannot make a second config.
            "idempotency_key": str(uuid.uuid5(uuid.NAMESPACE_URL, key)),
        }

    def portal_fields(self):
        if self.network == "unrestricted":
            return {"portals": {"ssh": True, "http_ports": {"values": [8080]}}}
        return {}

    def _key_prefix(self) -> str:
        if self.network == "unrestricted" and self.name == CONFIG_NAME:
            return "dot-bridge-cloud-worker:"
        return f"dot-bridge-cloud-worker:{self.name}:{self.network}:"

    def draft_patch(self, base_version_id: str | None, expected_revision: int | None) -> dict[str, Any]:
        patch: dict[str, Any] = {
            **self.portal_fields(),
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
    if policy in ({"disabled": {}}, {"unrestricted": {}}) and cfg.get("networkPolicy", policy) == policy:
        return next(iter(policy))
    return None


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
        override = bool((env.get(OFFLINE_ENV_OVERRIDE) or "").strip())
        missing = needs_setup and not override
        if override:
            action = f"Correct or unset {OFFLINE_ENV_OVERRIDE}. Then run dot_bridge configuration offline show."
        elif missing:
            action = "Run dot_bridge configuration offline create."
        else:
            action = (
                "Check the offline configuration in Codex settings. Then run dot_bridge configuration offline show."
            )
        return BridgeError(
            f"network=false requires a verified offline configuration ({why}). {action}",
            code="network_isolation_unsupported",
            details={"reason": why, "needs_setup": missing, "suggested_action": action},
        )

    service = ConfigService(asb)
    try:
        if _by_id(choice):
            cfg = service.read(choice)
        else:
            matches = service.find_named(choice)
            if len(matches) != 1:
                raise refuse(f"{len(matches)} owned configs match the selection", needs_setup=not matches)
            cfg = matches[0]
            if not use_cache:
                selected = cfg.get("id")
                if _identity_error(matches[0]):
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
    except PolicyRefusal:
        raise
    except (AsbRpcError, CloudEnvConfigError) as exc:
        raise refuse(f"lookup failed: {exc.code}") from exc
    if error := _identity_error(cfg, choice if _by_id(choice) else None):
        raise refuse(error)
    if network_of(cfg) != "disabled":
        raise refuse("the selected config does not have its network disabled")
    if not _empty_requirements(cfg):
        raise refuse("cannot verify empty secrets and runtime requirements")
    if not is_ready(cfg):
        # Older ListConfigs summaries can identify a candidate for display only.
        # Workers and the CLI always request a fresh ReadConfig (use_cache=False).
        if (
            use_cache
            and not _by_id(choice)
            and _field(cfg, "latest_ready_version_id")
            and not _field(cfg, "status")
            and not _field(cfg, "version_id")
        ):
            return Resolution(str(cfg["id"]), WORKSPACE_CWD, "offline:unverified", "Ready version unverified")
        raise refuse("no current ready version")
    return Resolution(
        str(cfg["id"]),
        str(cfg.get("cwd") or WORKSPACE_CWD),
        "offline:named",
        name=cfg.get("name") or OFFLINE_CONFIG_NAME,
        version_id=_field(cfg, "version_id"),
    )


def offline_command(asb: Any, home: Path, action: str, *, show_ids: bool = False) -> tuple[dict[str, Any], int]:
    """`configuration offline show|create`: the network-disabled config network=false workers use."""
    service = ConfigService(asb)
    spec = offline_spec()
    if action == "create" and (bridge_env.get(OFFLINE_ENV_OVERRIDE) or "").strip():
        action = "show"
    if action == "create":
        cfg, _ = ensure_config(asb, home, offline=True, timeout_s=900.0)
        matches = [cfg]
    elif action == "show":
        matches = service.find_named(spec.name)
    else:
        raise ValidationError("configuration offline takes show or create.")
    out: dict[str, Any] = {"live": [config_view(c, show_ids=show_ids) for c in matches]}
    try:
        out["resolves_to"] = resolve_offline(asb, home, use_cache=False).public()
        code = 0
    except BridgeError as exc:
        out.update(
            status="unverified",
            error={"code": exc.code, "message": str(exc)},
            suggested_action=exc.details.get("suggested_action", str(exc)),
        )
        code = 1
    return out, code


# --- the service ---


def _empty_requirements(cfg):
    return _count_values(cfg, "secrets") == 0 and _count_values(cfg, "runtime_requirements") == 0


def _count_values(cfg, key):
    value = _field(cfg, key)
    if key == "runtime_requirements" and cfg.get("runtimeRequirements", value) != value:
        return None
    if value is None:
        # Protobuf omits empty repeated fields. Explicit null is malformed.
        return None if key in cfg or (key == "runtime_requirements" and "runtimeRequirements" in cfg) else 0
    if isinstance(value, dict):
        if not value:
            return 0
        if set(value) != {"values"}:
            return None
        value = value["values"]
    return len(value) if isinstance(value, list) else None


def _remaining(seconds):
    if not math.isfinite(seconds) or seconds <= 0:
        raise CloudEnvConfigError("Invalid or expired timeout. Use a positive finite --timeout.")
    deadline = current_deadline()
    if deadline is None:
        return seconds
    left = deadline - time.monotonic()
    if left <= 0:
        raise CloudEnvConfigTimeout("Cloud setup timed out. Check dot_bridge configuration verify.")
    return min(seconds, left)


def _int(value: Any) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch("[0-9]{1,20}", value):
        return int(value)
    return None


LOOKUP_S = 8.0
_lookup_end = ContextVar("cloud_lookup_end", default=None)
_preparing = ContextVar("cloud_preparation", default=None)
_setup_owner = ContextVar("cloud_setup_owner", default=None)
_cleanup_context = ContextVar("cloud_cleanup_context", default=None)
_admitted = ContextVar("cloud_admission", default=None)


for_start = ContextVar("cloud_build_for_start", default=False)  # compute up makes this one for its own machine.
build_stages = ContextVar("cloud_build_stages", default=None)  # A list of (stage, when it began), or nobody asks.


def _stage(name):
    """Which part of a build begins now. So a slow build says afterwards, and to who waits, where its time went."""
    if (stages := build_stages.get()) is not None:
        stages.append((name, time.monotonic()))


def _check_cancelled():
    stop = _preparing.get()
    if stop is None:
        return
    if stop.is_set():
        raise CancelledError
    end = current_deadline()
    if end is not None and time.monotonic() >= end:
        raise BridgeError(
            "Cloud setup reached the startup deadline before admission. Check worker_result with verbose=true.",
            code="turn_timeout",
        )


def _preparation_wait(seconds):
    _check_cancelled()
    end = current_deadline()
    if end is not None:
        seconds = min(seconds, max(0, end - time.monotonic()))
    _preparing.get().wait(seconds)
    _check_cancelled()


def creation_notice(name, *, when="This spawn creates"):
    return (
        f"{when} the private configuration '{name}' on your account. It stays there. "
        "Only dot_bridge configuration delete removes it."
    )


def spawn_notice(pool, selection, *, offline):
    """Say before the work starts that this spawn leaves a lasting configuration on the account."""
    if not offline:
        return creation_notice(selection.creates) if getattr(selection, "creates", None) else None
    if readiness_history(pool.asb, pool.home).get("offline", {}).get("state") == "ready":
        return None
    return creation_notice(OFFLINE_CONFIG_NAME, when="If it is missing, this spawn creates")


def preflight(pool, *, builds=False):
    """Read before queueing. The slot holder prepares this selection and the fork rechecks it.

    Only a caller that `builds` may go on while the own configuration is still open. For all others the base
    configuration would be a silent replacement.
    """
    try:
        result = pool._managed_resolution()
    except CloudEnvConfigError as exc:
        if not builds or exc.details.get("state") != "publication_pending" or not _own_build_open(pool.home):
            raise
        return Resolution(
            BASE_CONFIG_ID, WORKSPACE_CWD, "fallback:base", "the own configuration is not built yet", needs_setup=True
        )
    # A custom pool resolver can report a transport failure as a fallback.
    if (result.detail or "").startswith("lookup failed:"):
        raise CloudEnvConfigError("Cloud configuration lookup failed. Retry the spawn.")
    if (result.name == CONFIG_NAME or result.needs_setup) and _snapshot_pending(pool.home).exists():
        _require_publication(pool.home)
    return result


def prepare(pool, selection, stop, *, offline, deadline=None, owner=None, closing=None):
    # Only reuse the admission read in this thread, for the first resolution.
    # After first-use setup, prepare_managed and the fork must both read fresh.
    cleanup = _cleanup_context.set(copy_context())
    token = _admitted.set(selection)
    cancellation = _preparing.set(stop)
    session = _setup_owner.set(owner)
    try:
        budget = dict(cancel=stop, await_changes=True, closing=closing)
        with request_deadline(deadline, **budget) if deadline is not None else nullcontext():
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
def publication_lock(path, timeout_s, name=CONFIG_NAME, *, image=True):
    """One build after the other for one journal, in the order of arrival. A user who waits for this command reads what
    it does: it waits for another build, or it makes the image of `name`. `timeout_s` is the limit of the wait only."""
    from .compute_record import noted
    from .compute_repeat import held_by, phase, take

    compute = compute_config_name(name)
    limit = _remaining(timeout_s)
    _stage("waiting for another build")
    try:
        turn = take(path, limit, typical_s=COMPUTE_IMAGE_S if compute else IMAGE_S)
    except Timeout as exc:
        what, who, _ = held_by(path)
        waited = f"{round(limit / 60)} min" if limit >= 60 else f"{limit:.0f} s"
        raise CloudEnvBusyError(
            f"Another {what} of this profile{who} still runs. This one waited {waited} for it, the limit of the wait. "
            "Nothing was changed. Run the same command again.",
            retry_after=120,
            details={"reason": "build_line"},
        ) from exc
    with turn, noted(path, "configuration", name=name, for_start=for_start.get()):
        usual = COMPUTE_IMAGE_MINUTES if compute else IMAGE_MINUTES
        phase("making the image" if image else None, usual)
        try:
            yield
        finally:
            phase(None)


@contextmanager
def _setup_lock(path, timeout_s, *, image=True):
    from .compute_record import noted

    stop = _preparing.get()
    if stop is None:
        with publication_lock(path, timeout_s, image=image):
            yield
        return
    from .compute_repeat import take

    _check_cancelled()
    try:
        guard = take(path, min(timeout_s, LOOKUP_S), pause=_preparation_wait)
    except Timeout:
        raise CloudEnvConfigError("Cloud configuration update in progress. Retry the spawn.") from None
    with guard, noted(path, "configuration"):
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
                raise CloudEnvConfigTimeout("Cloud configuration lookup timed out. Retry the spawn.")
        timeout = _remaining(timeout)
        res = self.asb.unary(CONFIG_METHODS[name], request, timeout=timeout)
        # The caller must first capture a created draft so its finally block can discard it.
        if name not in ("CREATE_ONBOARDING", "BEGIN_ONBOARDING_APPROVAL"):
            _check_cancelled()
        return res if isinstance(res, dict) else {}

    def list(self, *, on_page=None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        cursor = ""
        for _ in range(50):
            req: dict[str, Any] = {"limit": 100}
            if cursor:
                req["cursor"] = cursor
            res = self._call("LIST", req)
            page = _field(res, "data")
            items = page.get("values") if isinstance(page, dict) else page
            parts = [p for p in (res, page) if isinstance(p, dict)]
            cursors = [p[k] for p in parts for k in ("next_cursor", "nextCursor") if k in p]
            flags = [p[k] for p in parts for k in ("has_more", "hasMore") if k in p]
            cursor = cursors[0] if cursors else ""
            if (
                not isinstance(items, list)
                or any(not isinstance(item, dict) for item in items)
                or any(not isinstance(v, str) or v != cursor or v.strip() != v for v in cursors)
                or any(flag is not bool(cursor) for flag in flags)
                or any(
                    p.get(k) for p in parts for k in ("error", "partial", "next", "next_page_token", "nextPageToken")
                )
            ):
                raise CloudEnvConfigError("Incomplete cloud configuration listing. Run dot_bridge configuration show.")
            if on_page is not None:
                on_page(items)
            out.extend(items)
            if not cursor:
                return out
        raise CloudEnvConfigError("Cloud configuration listing was incomplete. Retry the lookup.")

    def draft_candidates(self, home=None, configs=None, wanted=None):
        """The private worker configurations with the setup of a release, or `wanted` alone if it is given.

        The present setup comes first, then the one of the release before, so that both releases choose alike."""
        spec = build_spec()
        previous = next(reversed(_older_setups(spec)), None)
        candidates, unusable = [], {}
        occupied = False
        for cfg in self.list() if configs is None else configs:
            name = cfg.get("name")
            if not worker_config_name(name) or _identity_error(cfg):
                continue
            if wanted and name != wanted:
                continue
            if reason := _why_unusable(cfg, spec, home):
                unusable.setdefault(reason, []).append(name)
            elif _field(cfg, "draft") is not None:
                occupied = True
            else:
                rank = {spec.fingerprint: 0, previous: 1}.get(config_view(cfg)["fingerprint"], 2)
                candidates.append((rank, name != CONFIG_NAME, name, cfg["id"]))
        if candidates:
            return [ident for *_, ident in sorted(candidates)]
        if occupied:
            what = (
                f"The configuration {wanted!r} has a draft." if wanted else "All verified configurations have drafts."
            )
            raise CloudEnvBusyError(what, retry_after=120)
        if wanted and not unusable:
            raise CloudEnvConfigError(f"No worker configuration of yours is named {wanted!r}.")
        raise CloudEnvConfigError(_none_usable(unusable))

    def find_named(self, name: str = CONFIG_NAME) -> list[dict[str, Any]]:
        """Configs with this exact name that this account owns."""
        return [c for c in self.list() if c.get("name") == name and _field(c, "is_owner") is True]

    def named_id(self, name):
        matches = self.find_named(name)
        if len(matches) != 1:
            raise CloudEnvConfigError(
                f"Expected exactly one owned config named {name!r}, found {len(matches)}. "
                + ("Rename duplicates in Codex settings." if matches else "Run dot_bridge configuration create."),
                details={"count": len(matches)},
            )
        ident = matches[0].get("id")
        if not _valid_id(ident):
            raise CloudEnvConfigError(
                "The service returned an invalid config ID format. Check the configuration in Codex settings."
            )
        return ident

    def read(self, config_id: str) -> dict[str, Any]:
        res = self._call("READ", {"environment_config_id": config_id})
        cfg = _field(res, "config")
        if not isinstance(cfg, dict):
            raise CloudEnvConfigError("ReadConfig returned no config.")
        return cfg

    def _create(self, spec):
        """The service answers a known key from its memory, also after somebody deleted that configuration. Then it says
        that nothing is there and makes nothing (measured 2026-12-26, 8 hours after the delete). The next fixed key makes
        a new one. A repeat after a lost reply takes the same way and finds the same configuration."""
        from .compute_draft import absent

        for attempt in range(CREATE_ATTEMPTS):
            try:
                return self._call("CREATE", spec.create_request(attempt), timeout=120.0)
            except AsbRpcError as exc:
                if attempt + 1 == CREATE_ATTEMPTS or not absent(exc):
                    raise

    def create(self, spec: ConfigSpec) -> dict[str, Any]:
        existing = self.find_named(spec.name)
        if existing:
            raise CloudEnvConfigError(
                f"A config named {spec.name!r} already exists; use `configuration update`.",
                details={"count": len(existing)},
            )
        res = self._create(spec)
        cfg = _field(res, "config")
        if not isinstance(cfg, dict) or not cfg.get("id"):
            raise CloudEnvConfigError("CreateConfig returned no config id.")
        return cfg

    def update(
        self, config_id: str, spec: ConfigSpec, *, expected_upgrade=None, before_write=None, authorized_source=None
    ) -> dict[str, Any]:
        """Draft the new content on the live version, then approve it (the approval builds a new version)."""
        cfg = self.read(config_id)
        if _identity_error(cfg, config_id) or cfg.get("name") != spec.name:
            raise CloudEnvConfigError("The selected config changed. Run dot_bridge configuration verify.")
        if cfg.get("portals") not in (None, {}, {"ssh": True}, spec.portal_fields().get("portals")):
            raise CloudEnvConfigError(
                "Foreign portal configuration. Updating this target would replace existing ports."
            )
        _require_vacant(cfg)
        base = _field(cfg, "version_id")
        if (
            not isinstance(base, str)
            or not base
            or not all(verify(cfg, spec)["checks"][k] for k in ("private", "provider_caas", "no_secrets"))
        ):
            raise CloudEnvConfigError("Cannot verify the config base or policy. Check dot_bridge configuration verify.")
        if expected_upgrade is not None and expected_upgrade != _upgrade_revision(cfg, spec):
            raise CloudEnvConfigError("The offered configuration changed. Run dot_bridge configuration verify.")
        if authorized_source is not None and _publication_source(cfg) != authorized_source:
            raise CloudEnvConfigError("The authorized source changed before update.")
        if before_write:
            before_write()
        res = self._call(
            "UPDATE_DRAFT",
            {"environment_config_id": config_id, "update": spec.draft_patch(base, None)},
            timeout=120.0,
        )
        receipt = _field(res, "config")
        draft = _field(receipt, "draft")
        revision = _int(_field(draft, "revision"))
        if (
            not isinstance(receipt, dict)
            or receipt.get("id") != config_id
            or not isinstance(draft, dict)
            or revision is None
            or revision < 1
            or _field(draft, "base_version_id") not in (None, base)
            or _field(receipt, "is_owner") is False
        ):
            raise CloudEnvConfigError("Cannot verify the new draft. Review the edit in Codex settings.")
        # Never replace a missing update receipt with whatever edit is visible now.
        fresh = self.read(config_id)
        expected = spec.draft_patch(base, None)
        if (
            _identity_error(fresh, config_id)
            or fresh.get("name") != spec.name
            or _field(fresh, "version_id") != base
            or _field(fresh, "draft") != draft
            or any(_field(draft, k) is not None and _field(draft, k) != v for k, v in expected.items())
            or not all(verify(fresh, spec)["checks"][k] for k in ("private", "provider_caas", "no_secrets"))
        ):
            raise CloudEnvConfigError("The draft changed before approval. Review the existing edit in Codex settings.")
        if expected_upgrade is not None or authorized_source is not None:
            return self.approve(config_id, receipt, require_receipt=True)
        return self.approve(config_id, receipt)

    def approve(self, config_id: str, cfg: dict[str, Any] | None = None, *, require_receipt=False) -> dict[str, Any]:
        """Approve the pending draft. Tries ApproveConfigDraft, then Begin/Complete (an operation)."""
        if not cfg or cfg.get("id") != config_id:
            raise CloudEnvConfigError("No matching draft receipt. Review the edit in ChatGPT Desktop.")
        draft = _field(cfg, "draft") if isinstance(_field(cfg, "draft"), dict) else {}
        revision = _int(_field(draft, "revision"))
        if revision is None or revision < 1:
            raise CloudEnvConfigError("Missing draft revision. Review the edit in ChatGPT Desktop.")
        req: dict[str, Any] = {"environment_config_id": config_id, "expected_revision": revision}
        try:
            res = self._call("APPROVE_DRAFT", req, timeout=120.0)
            out = _field(res, "config")
            if require_receipt and not isinstance(out, dict):
                raise CloudEnvConfigError("Missing config approval response. Verify for a fresh --if-release.")
            return out if isinstance(out, dict) else self.read(config_id)
        except PolicyRefusal:
            raise
        except AsbRpcError as exc:
            if (
                exc.__cause__
                or exc.status_code not in (None, 200, 404, 501)
                or str(exc.rpc_code).upper() not in ("NONE", "12", "UNIMPLEMENTED")
            ):
                raise CloudEnvConfigError(
                    "Config approval remains unconfirmed. Run dot_bridge configuration verify."
                ) from exc
            first = exc
        try:
            begin = self._call("BEGIN_APPROVAL", {**req, "idempotency_key": str(uuid.uuid4())}, timeout=120.0)
        except PolicyRefusal:
            raise
        except AsbRpcError as exc:
            raise CloudEnvConfigError(
                "API approval failed. In ChatGPT Desktop settings, approve the edit to 'dot-bridge cloud worker'.",
                details={"approve": first.code, "begin": exc.code},
            ) from exc
        op = _field(begin, "operation") if isinstance(_field(begin, "operation"), dict) else {}
        op_id = str(op.get("id") or "")
        if not op_id:
            raise CloudEnvConfigError("Missing approval operation. Review the edit in ChatGPT Desktop.")
        self.wait_operation(op_id)
        res = self._call(
            "COMPLETE_APPROVAL", {"environment_config_id": config_id, "operation_id": op_id}, timeout=120.0
        )
        out = _field(res, "config")
        if require_receipt and not isinstance(out, dict):
            raise CloudEnvConfigError("Missing config approval response. Verify for a fresh --if-release.")
        return out if isinstance(out, dict) else self.read(config_id)

    def wait_operation(self, op_id: str, timeout_s: float = 1800.0, *, environment=None) -> dict[str, Any]:
        end = self.clock() + _remaining(timeout_s)
        while True:
            op = self._call("READ_OPERATION", {"operation_id": op_id})
            if environment and (op.get("id") != op_id or _field(op, "environment_id") != environment):
                raise CloudEnvConfigError(
                    "Snapshot operation mismatch. Ask cloud support to check the original approval.",
                    details={"approval_conflict": True},
                )
            state = str(_field(op, "state") or "")
            if state in ("SUCCEEDED", "MANAGED_ENVIRONMENT_OPERATION_STATE_SUCCEEDED"):
                return op
            if state in ("FAILED", "MANAGED_ENVIRONMENT_OPERATION_STATE_FAILED"):
                failure = _field(op, "failure") if isinstance(_field(op, "failure"), dict) else {}
                raise CloudEnvConfigError(
                    "The config build failed. Check dot_bridge configuration verify.",
                    details={"code": str(failure.get("code") or "unknown"), "operation_failed": True},
                )
            if self.clock() >= end:
                raise CloudEnvConfigTimeout("Timed out waiting for the config build.")
            self.sleep(_remaining(min(15.0, end - self.clock())))

    def wait_ready(self, config_id: str, *, timeout_s: float = 1800.0, interval_s: float = 15.0) -> dict[str, Any]:
        """Poll until the config's current version is ready. Raises on a failed build."""
        end = self.clock() + _remaining(timeout_s)
        while True:
            cfg = self.read(config_id)
            status = str(_field(cfg, "status") or "")
            if is_ready(cfg):
                return cfg
            if status in ("failed", "error"):
                raise CloudEnvConfigError("The config build failed.", details={"status": status})
            if self.clock() >= end:
                raise CloudEnvConfigTimeout("Timed out waiting for a ready config version.", details={"status": status})
            self.sleep(_remaining(min(interval_s, end - self.clock())))


def _require_vacant(cfg):
    if cfg.get("draft") is not None:
        raise CloudEnvConfigError(
            "Finish the existing draft in Codex settings. Then run dot_bridge configuration update.",
            details={"next_call": None},
        )


def is_ready(cfg: dict[str, Any]) -> bool:
    """Ready: status ready and the current version is the latest ready one."""
    version = _field(cfg, "version_id")
    ready = _field(cfg, "latest_ready_version_id")
    return (
        str(_field(cfg, "status") or "") == READY_STATUS
        and isinstance(ready, str)
        and bool(ready.strip())
        and ready == version
    )


def config_view(cfg: dict[str, Any], *, show_ids: bool = False) -> dict[str, Any]:
    """The safe summary of a config: hashes unless show_ids, lengths instead of script bodies."""

    def ident(value: Any) -> Any:
        if not value:
            return None
        return value if show_ids else short_hash(value)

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
        "network": network_of(cfg),
        "install_script_bytes": len(str(_field(cfg, "install_script") or "").encode("utf-8")),
        "start_skill_bytes": len(str(_field(cfg, "start_skill") or "").encode("utf-8")),
        "fingerprint": content_fingerprint(_field(cfg, "install_script"), _field(cfg, "start_skill"), cfg.get("cwd")),
        "secrets": _count_values(cfg, "secrets"),
        "runtime_requirements": _count_values(cfg, "runtime_requirements"),
        "draft_pending": isinstance(draft, dict) and bool(draft),
    }


def verify(cfg: dict[str, Any], spec: ConfigSpec) -> dict[str, Any]:
    """Every property the bridge relies on, checked on the live config.

    "ok" needs the setup of this version, as compute up does. For drafts and managed workers see _worker_checks."""
    view = config_view(cfg)
    checks = {
        "id_format": _valid_id(cfg.get("id")),
        "owned": view["owner"] is True,
        "private": view["share"] == SHARE_PRIVATE,
        "provider_caas": view["provider"] == PROVIDER,
        "no_secrets": view["secrets"] == 0 and view["runtime_requirements"] == 0,
        "network_unrestricted": view["network"] == "unrestricted",
        "cwd": view["cwd"] == spec.cwd,
        "content_current": view["fingerprint"] == spec.fingerprint,
        "portal_current": cfg.get("portals") == spec.portal_fields().get("portals"),
        "content_known": view["fingerprint"]
        in (spec.fingerprint, *RELEASE_FINGERPRINTS.values(), *PREVIOUS_COMPUTE_RECIPES),
        "ready": view["ready"],
    }
    return {"ok": all(checks.values()), "checks": checks, "config": view, "local_fingerprint": spec.fingerprint}


SETUP_CHECKS = ("content_current", "content_known", "portal_current")


def _worker_checks(cfg, spec):
    """What drafts and managed workers need. The setup of each release serves them, also without its portal."""
    report = verify(cfg, spec)
    checks = report["checks"]
    recipe = report["config"]["fingerprint"]
    if recipe != spec.fingerprint and recipe in RELEASE_FINGERPRINTS.values():
        checks.update(content_current=True, portal_current=True)
    elif recipe in PREVIOUS_COMPUTE_RECIPES and checks["portal_current"]:
        checks["content_current"] = True
    return checks


def _verify_worker(cfg, spec):
    """verify, with "ok" for drafts and managed workers. The checks still show an older setup."""
    return {**verify(cfg, spec), "ok": all(_worker_checks(cfg, spec).values())}


def _some(names):
    more = f" and {len(names) - 5} more" if len(names) > 5 else ""
    return ", ".join(repr(name) for name in sorted(names)[:5]) + more


def _why_unusable(cfg, spec, home):
    """What keeps this version from using a worker configuration. None if nothing does."""
    checks = _worker_checks(cfg, spec)
    if cfg.get("name") == CONFIG_NAME and home and _snapshot_pending(home).exists():
        try:
            call = _publication_exit(_pending_record(_snapshot_pending(home)), home)[1]
        except (BridgeError, OSError, TypeError, ValueError):
            call = None
        return "unfinished snapshot, run " + (call or "dot_bridge configuration verify")
    if not (checks["content_known"] and checks["cwd"]):
        return "setup of an unknown version"
    if not checks["ready"]:
        return "not ready"
    if not all(checks.values()):
        return "changed access, network or secret settings"
    return None


def _none_usable(unusable):
    """No draft can start: each reason with the names it holds for, then the one command that helps."""
    if not unusable:
        return "No worker configuration on this account. Run dot_bridge configuration create."
    parts = []
    for reason, names in unusable.items():
        parts.append(f"{reason}: {_some(names)}")
    text = f"No usable worker configuration ({'; '.join(parts)})."
    if any(", run " in reason for reason in unusable):
        return text
    if any(CONFIG_NAME in names for names in unusable.values()):
        return text + " Run dot_bridge configuration verify."
    return text + " Run dot_bridge configuration create for a new one."


_BRIDGE_NAME = re.compile(r"dot-bridge [a-z-]+(?: [a-z-]+)*(?: [1-9][0-9]{0,3})?")


def draft_refusal(configs, home, retry, busy_until):
    """Why no draft can start: what to wait for or stop first, then the free bridge configurations not used here.

    busy_until(config_id) names what holds a configuration, or None. This never selects a configuration.
    """
    spec = build_spec()
    owned = [c for c in configs if _field(c, "is_owner") is True and _valid_id(c.get("id"))]
    busy, unused = [], []
    numbered = named = False
    for cfg in owned:
        name = cfg.get("name")
        # Other projects are not the bridge's business.
        if not isinstance(name, str) or not (worker_config_name(name) or _BRIDGE_NAME.fullmatch(name)):
            continue
        try:
            reason = _why_unusable(cfg, spec, home)
        except (TypeError, ValueError):
            continue
        known = reason != "setup of an unknown version"
        if compute_config_name(name):
            reason = "only for compute up"
        elif not worker_config_name(name):
            reason = "this version does not use that name"
        numbered |= known and name != CONFIG_NAME and worker_config_name(name)
        held = busy_until(cfg["id"]) or ("until its open draft ends" if _field(cfg, "draft") is not None else None)
        if reason is None:
            busy.append(f"{name!r} ({held or 'refused or released a moment ago'})")
            named |= bool(re.search(r"\benv-[0-9a-f]{32}\b", held or ""))
        elif not held:
            unused.append(f"{name!r} ({reason})")
    text = "Local compute reservations are busy."
    if busy:
        text += f" Busy: {', '.join(busy)}."
    text += f" Retry in {math.ceil(retry)} s" + (", or stop a lease named here that nobody needs." if named else ".")
    if unused:
        text += f" Free, but not usable for a draft: {', '.join(unused)}."
        # Offered once. The new configuration is current, so later refusals leave it out.
        if not numbered:
            text += (
                " Only if the owner wants one more slot for good: dot_bridge configuration pool add 1. "
                "That configuration stays until dot_bridge configuration delete."
            )
    return text


def configured_uses():
    """Names and ids that this profile takes without a lease or a saved selection, each with the reason."""
    uses = {
        CONFIG_NAME: "Default for managed workers and drafts.",
        OFFLINE_CONFIG_NAME: "Default for workers without network access.",
        COMPUTE_CONFIG_NAME: "Default for compute up.",
    }
    for value, reason in (
        (_wire_choice(), f"Chosen by {WIRE_KEY} in wire.json."),
        (bridge_env.get(ENV_OVERRIDE), f"Chosen by {ENV_OVERRIDE}."),
        (bridge_env.get(OFFLINE_ENV_OVERRIDE), f"Chosen by {OFFLINE_ENV_OVERRIDE}."),
    ):
        if value and value.strip():
            uses[value.strip()] = reason
    return uses


# --- which config a worker forks onto ---


def _selection_path(home: Path) -> Path:
    return home / ".dot_bridge" / SELECTION_FILE


def read_selection(home: Path) -> str | None:
    """The `configuration select` choice: a config name, an asenvcfg_ id, or None."""
    try:
        data = json.loads(read_shared(_selection_path(home)))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise CloudEnvConfigError(
            "Cannot read the saved selection. Run dot_bridge configuration select default."
        ) from exc
    if isinstance(data, dict) and data.get("version") != SELECTION_VERSION:
        return None
    if isinstance(data, dict):
        value = data.get("config")
        if isinstance(value, str) and value.strip():
            return value
    raise CloudEnvConfigError("Invalid saved selection. Run dot_bridge configuration select default.")


def write_selection(home: Path, value: str | None) -> Path:
    """Persist the choice (None clears it). Atomic: a temp file in the same directory, then rename."""
    path = _selection_path(home)
    make_directory(path.parent, parents=True, exist_ok=True)
    if value is None:
        path.unlink(missing_ok=True)
        return path
    value = value.strip()
    _by_id(value)
    if not value or len(value) > 129 or any(ord(c) < 32 for c in value):
        raise ValidationError("A config selection is a config name or an asenvcfg_ id.")
    body = {
        "version": SELECTION_VERSION,
        "config": value,
        "selected_at": dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z"),
    }
    atomic_write_text(path, json.dumps(body, indent=1) + "\n")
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
    # The name of the configuration that a spawn has to create first.
    creates: str | None = None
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

    Order: DOT_BRIDGE_CLOUD_ENV_CONFIG, `configuration select`, an overridden wire.json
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
        if choice is None and _selection_path(home).exists():
            raise CloudEnvConfigError("Unsupported saved selection. Run dot_bridge configuration select default.")
    if not choice:
        choice, origin = _wire_choice(), "wire"
    if not choice:
        choice, origin = CONFIG_NAME, "default"
    choice = choice.strip()
    key = (str(home), f"{origin}:{choice}")
    now = clock()
    if use_cache and not _snapshot_pending(home).exists():
        with _cache_lock:
            hit = _cache.get(key)
        if hit and now - hit[0] < RESOLVE_TTL_S:
            return hit[1]
    end = time.monotonic() + LOOKUP_S
    token = _lookup_end.set(end)
    try:
        with request_deadline(end):
            res = _resolve_choice(asb, choice, origin, home)
        if time.monotonic() >= end:
            raise CloudEnvConfigTimeout("Cloud configuration lookup timed out. Retry the spawn.")
        if res.needs_setup:
            _require_publication(home)
        if origin != "default" and res.source == "fallback:base":
            raise CloudEnvConfigError(
                f"Required worker configuration unavailable ({res.detail}). {_DESELECT[origin]}",
                details={"next_call": "dot_bridge configuration select default" if origin == "selected" else None},
            )
        if not use_cache and (res.detail or "").startswith("lookup failed:"):
            raise CloudEnvConfigError("Cloud configuration lookup failed. Retry the spawn.")
    except (CancelledError, CloudEnvConfigError, PolicyRefusal):
        raise
    except Exception as exc:
        # A failed fresh read must never turn into permission to fork on the base config.
        raise CloudEnvConfigError("Cloud configuration lookup failed. Retry the spawn.") from exc
    finally:
        _lookup_end.reset(token)
    with _cache_lock:
        remember(_cache, key, (now, res))
    return res


def _require_publication(home):
    pending = _snapshot_pending(home)
    if pending.exists():
        action, call = _publication_exit(_pending_record(pending), home)
        if (note := publisher(home, CONFIG_NAME)) is not None:
            action, call = publishing_text(CONFIG_NAME, note) + " Try again then.", None
        raise CloudEnvConfigError(
            f"Snapshot publication pending. {action}",
            details={"state": "publication_pending", "suggested_action": action, "next_call": call},
        )


_DESELECT = {
    "env": f"Unset {ENV_OVERRIDE} to use the profile selection.",
    "wire": f"Remove the {WIRE_KEY} override from wire.json.",
    "selected": "Run dot_bridge configuration select default.",
}


def _resolve_choice(asb: Any, choice: str, origin: str, home: Path) -> Resolution:
    if choice.lower() in ("base", BASE_CONFIG_ID):
        return Resolution(BASE_CONFIG_ID, WORKSPACE_CWD, f"{origin}:base")
    service = ConfigService(asb)
    explicit_id = _by_id(choice)
    try:
        if explicit_id:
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
                    creates=CONFIG_NAME if choice == CONFIG_NAME else None,
                )
            cfg = matches[0]
    except PolicyRefusal:
        raise
    except (AsbRpcError, CloudEnvConfigError) as exc:
        return Resolution(BASE_CONFIG_ID, WORKSPACE_CWD, "fallback:base", f"lookup failed: {exc.code}")
    if error := _identity_error(cfg, choice if _by_id(choice) else None):
        return Resolution(BASE_CONFIG_ID, WORKSPACE_CWD, "fallback:base", error)
    if cfg.get("name") == CONFIG_NAME:
        _require_publication(home)
    if not is_ready(cfg):
        return Resolution(
            BASE_CONFIG_ID,
            WORKSPACE_CWD,
            "fallback:base",
            "selected config has no ready version",
            needs_setup=choice == CONFIG_NAME,
        )
    name = cfg.get("name")
    if worker_config_name(name):
        checks = _worker_checks(cfg, build_spec())
        if not checks["content_known"]:
            if cfg.get("draft") is not None:
                _require_vacant(cfg)
            # configuration update changes only the configuration with the default name.
            main = name == CONFIG_NAME
            action = (
                "Run `dot_bridge configuration update` to replace the setup (usually 2 to 4 minutes)."
                if main
                else _DESELECT.get(origin, "Run dot_bridge configuration verify.")
            )
            call = "dot_bridge configuration select default" if origin == "selected" else None
            raise CloudEnvConfigError(
                f"Setup of an unknown version: {name!r}. {action}",
                details={"next_call": "dot_bridge configuration update" if main else call},
            )
        if not all(checks.values()):
            raise CloudEnvConfigError(
                "The named worker config failed verification. Run `dot_bridge configuration verify`."
            )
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


# --- `dot_bridge configuration` ---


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


def manifest_argv(mode, *, guest=False, relay_digest=None):
    """The read-only attestation program. Only a bake writes: the manifest and its copy."""
    return [
        "/bin/sh",
        "-c",
        'export PATH="$HOME/.local/bin:$PATH"; exec /usr/bin/python3 -I -c "$@"',
        "manifest",
        _read_text(SOURCE_DIR / "compute-manifest.py"),
        "guest" if guest else "direct",
        mode,
        relay_digest or _read_text(SOURCE_DIR / "relay/dbrelay.sha256").split()[0].removeprefix("PINNED_SHA256="),
    ]


def guest_manifest(env, environment_id, *, expected=None, guest=False, relay_digest=None):
    argv = manifest_argv("bake" if expected is None else "verify", guest=guest, relay_digest=relay_digest)
    if expected is not None:
        if not _HEX64.fullmatch(expected):
            raise CloudEnvConfigError("Invalid operator manifest digest.")
        argv.append(expected)
    result = env.execute(environment_id, argv, cwd="/workspace", timeout_ms=180000)
    actual = result["stdout"].strip()
    if result.get("exit_code") != 0 or not _HEX64.fullmatch(actual) or (expected is not None and actual != expected):
        detail = _manifest_difference(result.get("stderr")) if expected is not None else ""
        repairable = bool(detail) and not guest and result.get("exit_code") is not None
        if repairable:
            detail += " Run `dot_bridge compute repair LEASE` to see what it can restore."
        unfinished = result.get("exit_code") is None  # The service ended the check, so it says nothing.
        raise CloudEnvConfigError(
            "Snapshot executable or manifest verification failed." + detail,
            details={"reason": "check_unfinished"} if unfinished else {"repairable": repairable},
        )
    return actual


def _manifest_difference(stderr):
    """The refusal's own report of what changed since the bake, or nothing (the diagnosis never replaces it)."""
    try:
        line = next(
            line for line in reversed(str(stderr or "").splitlines()) if line.startswith("manifest-difference: ")
        )
        data = json.loads(line.removeprefix("manifest-difference: "))
        entries = [redact_text(str(entry))[:160] for entry in data["entries"]][:4]
        reason = redact_text(str(data["reason"]))[:160]
        count = int(data["count"])
    except (StopIteration, ValueError, KeyError, TypeError):
        return ""
    if not entries:
        return f" The lease manifest check reported: {reason}."
    more = f" and {count - len(entries)} more" if count > len(entries) else ""
    return f" Changed since the bake: {'; '.join(entries)}{more}."


_UPDATE_CALL = re.compile(r"`?(?:dot_bridge )?configuration (update|verify)\b`?(?!`? --compute-configuration| offered)")


def name_update_calls(value, name, home=None):
    """compute's own publication: every update suggestion names compute's configuration.

    A plain `configuration update` republishes the shared worker configuration, which compute never changes. Applied
    to messages, details and argv emitted for a compute publication (strings, lists and dicts, recursively)."""
    if numbered_config_name(name) and isinstance(value, str):
        return _UPDATE_CALL.sub(f'dot_bridge configuration pool update "{name}"', value)
    if numbered_config_name(name) and isinstance(value, dict):
        return {k: name_update_calls(v, name, home) for k, v in value.items()}
    if not compute_config_name(name):
        return value
    if isinstance(value, str):
        from .owned_compute import _display_command

        def command(match):
            verb = match[1]
            if home is None:
                return f'dot_bridge configuration {verb} --compute-configuration "{name}"'
            argv = [
                launcher_command(),
                "--codex-home",
                str(home.resolve()),
                "configuration",
                verb,
                "--compute-configuration",
                name,
            ]
            return _display_command(argv)["action"]

        if home is not None:
            # Cleanup may already have supplied the name before it learned the profile.
            named = re.compile(
                r'dot_bridge configuration (update|verify) --compute-configuration "' + re.escape(name) + r'"'
            )
            value = named.sub(command, value)
        return _UPDATE_CALL.sub(command, value)
    if isinstance(value, list):
        if (
            all(isinstance(v, str) for v in value)
            and "configuration" in value
            and value[value.index("configuration") + 1 : value.index("configuration") + 2] in (["update"], ["verify"])
        ):
            at = value.index("configuration") + 2
            argv = list(value)
            if "--compute-configuration" not in argv:
                argv[at:at] = ["--compute-configuration", name]
            if home is not None and "--codex-home" not in argv and argv[0] == "dot_bridge":
                argv[1:1] = ["--codex-home", str(home.resolve())]
            if argv[0] == "dot_bridge":
                argv[0] = launcher_command()
            return argv
        return [name_update_calls(v, name, home) for v in value]
    if isinstance(value, dict):
        return {k: name_update_calls(v, name, home) for k, v in value.items()}
    return value


def name_update_error(exc, name, home=None):
    """Rewrite an exception raised by a compute publication in place (message and details)."""
    if (compute_config_name(name) or numbered_config_name(name)) and isinstance(exc, BridgeError):
        if isinstance(exc, CloudEnvConfigError):
            exc.config_name, exc.profile_home = name, home
        exc.args = (name_update_calls(str(exc), name, home), *exc.args[1:])
        exc.details = name_update_calls(exc.details, name, home)
    return exc


def compute_journals(home):
    """The scoped publication journals: (name, path, record) for every file whose record names a compute or a
    numbered configuration and hashes to that file. Anything else in the directory is ignored."""
    for path in sorted((home / ".dot_bridge").glob("cloud-snapshot.*.pending")):
        try:
            record = _pending_record(path)
        except (OSError, ValueError, BridgeError):
            continue
        name = record.get("name")
        if (compute_config_name(name) or numbered_config_name(name)) and _snapshot_pending(home, name) == path:
            yield name, path, record


def _write_journal(path: Path, record: dict[str, Any]) -> None:
    """A build takes minutes. It must not end because another program held this small file for some seconds."""
    from .sessions import _atomic_write_json

    _atomic_write_json(path, record, attempts=JOURNAL_ATTEMPTS)


def _snapshot_pending(home: Path, name: str | None = None) -> Path:
    """The publication journal. compute's own and each numbered configuration keep their own journal, so an
    interrupted build of one never suppresses the shared worker route; everything else keeps the released path."""
    if name is not None and (compute_config_name(name) or numbered_config_name(name)):
        return home / ".dot_bridge" / f"cloud-snapshot.{hashlib.sha256(name.encode()).hexdigest()[:16]}.pending"
    return home / ".dot_bridge" / "cloud-snapshot.pending"


def _publication_lock_path(home, name):
    pending = _snapshot_pending(home, name)
    if compute_config_name(name):
        return pending.with_suffix(".lock")
    return pending.parent / "cloud-config.lock"


def publication_journal(home, name, config_id):
    """Return the journal for this publication and whether it fences this target."""
    scoped = _snapshot_pending(home, name)
    # Update moves a positively bound legacy receipt to the scoped path under the
    # publication lock. Readers outside the lock must check the source first.
    legacy = _snapshot_pending(home)
    older = {}
    if scoped != legacy and _valid_id(config_id):
        try:
            older = _pending_record(legacy)
        except (CloudEnvConfigError, OSError):
            pass
    record = _pending_record(scoped)
    bound = record.get("config")
    if scoped.exists() and (name is None or not _valid_id(bound) or bound == config_id):
        return scoped, record, True
    if older and older.get("name") == name and older.get("config") == config_id:
        return legacy, older, True
    return scoped, {}, False


def publisher(home, name):
    """The note of the live command that publishes `name` now ({} while it has none), or None."""
    from .compute_record import holder
    from .compute_repeat import is_held

    path = _publication_lock_path(home, name)
    if not path.exists():
        return None
    note = holder(path)
    if compute_config_name(name):
        return {} if note is None and is_held(path) else note
    return note if note and note.get("name", CONFIG_NAME) == name else None  # These names share one lock.


def publishing_text(name, note):
    """One sentence for everybody who finds a configuration whose image is still being made."""
    who = "another command"
    if note:
        who = f"process {note['pid']} since {dt.datetime.fromtimestamp(note['since'], dt.UTC):%H:%M} UTC"
    usual = COMPUTE_IMAGE_MINUTES if compute_config_name(name) else IMAGE_MINUTES
    return f"{name!r} is still being published by {who}. That usually takes {usual} minutes."


def publishing_facts(name, note):
    usual = COMPUTE_IMAGE_MINUTES if compute_config_name(name) else IMAGE_MINUTES
    since = dt.datetime.fromtimestamp(note["since"], dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if note else None
    return {"process": note.get("pid"), "since": since, "usual_minutes": usual}


def publication_state(asb, home, name, config_id, *, receipt):
    """("publishing", note), ("unfinished", journal) or None for a configuration of this profile.

    `receipt`: this profile has a receipt of its image."""
    compute = compute_config_name(name)
    if not (compute or numbered_config_name(name) or name == CONFIG_NAME):
        return None
    _, record, pending = publication_journal(home, name, config_id)
    if not pending and (receipt or not compute):
        return None
    if (note := publisher(home, name)) is not None:
        return "publishing", note
    if pending or (_valid_id(config_id) and made_here(asb, home, config_id).exists()):
        # It can have ended between the first look and this one.
        if pending and not publication_journal(home, name, config_id)[2]:
            return None
        return "unfinished", record
    return None


def readiness_history(asb, home, observations=None):
    path = home / ".dot_bridge" / "cloud-readiness.json"
    if observations is None and not path.exists():
        return {}
    try:
        make_directory(path.parent, parents=True, exist_ok=True)
        with FileLock(str(path) + ".lock", timeout=5):
            return _readiness_history(asb, home, observations)
    except (Timeout, OSError):
        return {}


def _readiness_history(asb, home, observations=None):
    """Diagnostic history only. Never consult this file when selecting a fork."""
    from .container_lock import compute_root

    path = home / ".dot_bridge" / "cloud-readiness.json"
    try:
        if observations is None and not path.is_file():
            return {}
        account = compute_root(home, asb).name
        now = time.time()
        try:
            record = json.loads(read_shared(path))
        except (FileNotFoundError, ValueError):
            record = {}
        if not isinstance(record, dict) or record.get("account") != account:
            record = {"account": account}
        history = {}
        for name in ("managed", "offline"):
            value = (observations or {}).get(name)
            if isinstance(value, bool):
                record[name] = {"ready": value, "at": now}
            item = record.get(name)
            if (
                not isinstance(item, dict)
                or type(item.get("at")) not in (float, int)
                or not isinstance(item.get("ready"), bool)
            ):
                continue
            if 0 < item["at"] <= now:
                history[name] = {
                    "state": "ready" if item["ready"] else "unavailable",
                    "age_s": round(now - item["at"], 2),
                    "at": item["at"],
                }
        if observations and any(isinstance(observations.get(k), bool) for k in ("offline", "managed")):
            _write_journal(path, record)
        return history
    except Exception:
        # A missing account binding, corrupt history or read-only profile cannot stall a probe.
        return {}


def config_readiness(asb: Any, home: Path) -> dict[str, Any]:
    """One read for both default names. Unknown is different from absent."""
    try:
        owned = [c for c in ConfigService(asb).list() if _field(c, "is_owner") is True]
    except Exception as exc:
        return {"managed": None, "offline": None, "error_code": getattr(exc, "code", "lookup_failed")}
    out = {}
    for mode, name in (("managed", CONFIG_NAME), ("offline", OFFLINE_CONFIG_NAME)):
        matches = [c for c in owned if c.get("name") == name]
        ready = len(matches) == 1 and not _identity_error(matches[0]) and is_ready(matches[0])
        out[mode] = ready and (
            network_of(matches[0]) == "disabled" and _empty_requirements(matches[0])
            if mode == "offline"
            else not _snapshot_pending(home).exists() and all(_worker_checks(matches[0], build_spec()).values())
        )
    chosen = (bridge_env.get(ENV_OVERRIDE) or "").strip() or _selection_path(home).exists() or _wire_choice()
    if not chosen and not any(c.get("name") == CONFIG_NAME for c in owned):
        out["creates"] = CONFIG_NAME
    return out


def made_here(asb: Any, home: Path, config_id: str) -> Path:
    """The record that this computer made a configuration.

    The service never says which configuration a running machine uses (measured 2026-12-16, 2026-12-18 and
    2026-12-26). An update or a deletion therefore starts only with a configuration that has this record."""
    from .container_lock import compute_root, workspace_root

    name = hashlib.sha256(config_id.encode()).hexdigest()
    return workspace_root(compute_root(home, asb)) / "made-configurations" / name


def _create_here(service: ConfigService, home: Path, spec: ConfigSpec) -> dict[str, Any]:
    cfg = service.create(spec)
    try:
        record = made_here(service.asb, home, str(cfg["id"]))
        make_directory(record.parent, parents=True, exist_ok=True)
        record.touch(mode=0o600)
    except (BridgeError, OSError):
        pass  # It then counts as made elsewhere, and nothing here changes it.
    return cfg


def ensure_config(
    asb: Any,
    home: Path,
    *,
    offline: bool = False,
    wait: bool = True,
    timeout_s: float = 1800.0,
    line_s: float | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Single create path for setup, CLI and workers. A ready initial version can still need baking.

    `timeout_s` is the limit of the work, and `line_s` the one of the wait for another build before it."""
    service = ConfigService(asb)
    name = OFFLINE_CONFIG_NAME if offline else CONFIG_NAME
    pending = _snapshot_pending(home)
    make_directory(pending.parent, parents=True, exist_ok=True)
    try:
        with (
            _setup_lock(pending.parent / "cloud-config.lock", line_s or timeout_s, image=wait and not offline),
            request_deadline(time.monotonic() + _remaining(timeout_s)),
        ):
            matches = service.find_named(name)
            _check_cancelled()
            if len(matches) > 1:
                raise CloudEnvConfigError("Multiple owned configs have the same worker name.")
            if matches:
                cfg = matches[0]
                if wait and not _identity_error(cfg):
                    selected = cfg["id"]
                    cfg = service.read(selected)
                    if _identity_error(cfg, selected) or cfg.get("name") != name:
                        raise CloudEnvConfigError("The selected config changed. Run dot_bridge configuration verify.")
            else:
                spec = offline_spec() if offline else build_spec()
                if not offline:
                    _bind_pending(pending, spec, None)
                cfg = _create_here(service, home, spec)
                if not offline:
                    _bind_pending(pending, spec, str(cfg["id"]), source=_publication_source(cfg), own=True)
            if error := _identity_error(cfg):
                raise CloudEnvConfigError(f"Cannot use this config ({error}). Run dot_bridge configuration verify.")
            config_id = str(cfg["id"])
            out = {"changed": not matches}
            if wait and not is_ready(cfg):
                cfg = service.wait_ready(config_id, timeout_s=timeout_s)
            if _identity_error(cfg, config_id) or cfg.get("name") != name:
                raise CloudEnvConfigError("The selected config changed. Run dot_bridge configuration verify.")
            if not wait and not offline and pending.exists():
                out.update(
                    status="publication_pending",
                    publication_pending=True,
                    action="Run dot_bridge configuration update.",
                )
            if wait and not offline and pending.exists():
                _check_cancelled()
                cfg, build = _publish(service, config_id, build_spec(), pending, timeout_s)
                _snapshot_result(out, build)
                out["changed"] = True
            if wait and not offline:
                out["verify"] = _verify_worker(cfg, build_spec())
                if not out["verify"]["ok"]:
                    out.update(
                        status="unverified",
                        suggested_action="Worker config is invalid. Run dot_bridge configuration verify.",
                    )
                elif not out.get("status"):
                    _end_helpers(asb, home, config_id)
                    _show_cleanup(out, asb, home, config_id)
            if offline and (network_of(cfg) != "disabled" or not _empty_requirements(cfg)):
                raise BridgeError(
                    "Offline policy or requirements failed verification. Check Codex settings.",
                    code="network_isolation_unsupported",
                )
            clear_resolution_cache()
            _offline_cache.clear()
            return cfg, out
    except (CloudEnvBusyError, CloudEnvConfigError, PolicyRefusal):
        raise
    except (Timeout, OSError, AsbRpcError, KeyError) as exc:
        cause = setup_cause(exc)
        cleanup = getattr(exc, "details", {}).get("cleanup")
        action = (
            (cleanup.get("recovery") or "Run dot_bridge env gc.") if cleanup else "Run dot_bridge configuration verify."
        )
        unsent = "The task was not sent. " if _preparing.get() is not None else ""
        raise CloudEnvConfigError(
            f"Cloud setup failed ({cause}). {unsent}{action}",
            details={"cause": cause, **({"cleanup": cleanup} if cleanup else {})},
        ) from exc


def setup_cause(exc):
    """The cause in one word. A request without an answer in time is a timeout, whatever its error class."""
    if getattr(exc, "status_code", None) == 504 or isinstance(exc.__cause__, TimeoutError | httpx.TimeoutException):
        return "timeout"
    return getattr(exc, "code", type(exc).__name__)


def _publication_exit(record, home):
    from .env_access import Environments

    if record.get("generation") and not record.get("operation"):
        lease = Environments(home, None, None).record(str(record.get("worker")))
        if not lease or not Environments._bound_onboarding(lease):
            return "Approval proof is missing. Ask cloud support to check the original approval.", None
    if record.get("approval_failed") or record.get("approval_conflict"):
        return "Ask cloud support to check the original approval.", None
    return "Run dot_bridge configuration update.", "dot_bridge configuration update"


def _publication_view(home, live):
    """What is known about an unfinished snapshot, and what the update command would do. Reads only."""
    path = _snapshot_pending(home)
    since = path.stat().st_mtime
    try:
        record = _pending_record(path)
        action, call = _publication_exit(record, home)
        state = "approval_requested" if record.get("generation") else "not_built"
    except CloudEnvConfigError as exc:
        record, state, action, call = {}, "unreadable", str(exc), None
    if (note := publisher(home, CONFIG_NAME)) is not None:
        state, action, call = "publishing", publishing_text(CONFIG_NAME, note), None
    effect = (
        "dot_bridge configuration update builds the snapshot in a container. Then it publishes the snapshot to this "
        "private "
        "configuration on your account. "
    ) + (
        "The next managed worker also does this."
        if record.get("own_create")
        else "Until then no managed worker starts with it."
    )
    return {
        "name": CONFIG_NAME,
        "id": live[0]["id"] if len(live) == 1 else None,
        "state": state,
        "since": dt.datetime.fromtimestamp(record.get("created") or since, dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "explanation": effect if call else action,
        "next_call": call,
    }


def _marker(pending):
    """The pending configuration and content, without the note that our own create made it."""
    return {k: v for k, v in _pending_record(pending).items() if k != "own_create"}


def _own_build_open(home):
    """True only if the reply to our create named this configuration, and nothing was approved since."""
    record = _pending_record(_snapshot_pending(home))
    # The base revision is checked again before the build. Any other field belongs to an approval or a guest image.
    known = {"fingerprint", "config", "own_create", "name", "authorized_source", "bake_source"}
    return (
        record.get("own_create") is True
        and record.keys() <= known
        and bool(record.get("config"))
        and record.get("fingerprint") == build_spec().fingerprint
        and record.get("name", CONFIG_NAME) == CONFIG_NAME
    )


def remove_pending(path):
    """Delete a journal of a build. On Windows another command that reads it, or a virus scanner, refuses that for a
    moment, and one small file must not end a build."""
    retry_sharing_violation(lambda: path.unlink(missing_ok=True), attempts=JOURNAL_ATTEMPTS)


def _pending_record(path):
    if not path.exists():
        return {}
    try:
        record = json.loads(read_shared(path) or "{}")  # Its owner can replace or delete it meanwhile.
        if isinstance(record, dict):
            return record
    except FileNotFoundError:
        return {}
    except ValueError:
        pass
    raise CloudEnvConfigError("Cannot read the pending snapshot. Restore the last valid snapshot journal from backup.")


def finished_helpers(manager, config_id):
    """The machines of finished builds of this profile that hold `config_id` until the service confirms their end.
    Nobody works on them. Every other lease, and one whose receipts do not match, is left out."""
    from .container_lock import compute_root

    unclear = ("identity_conflict", "approval_conflict", "account_changed")
    found = {
        handle: row.get("account")
        for handle, row in manager.records(errors={}).items()
        if row.get("snapshot")
        and row.get("published")
        and row.get("state") == "cleanup_pending"
        and "compute" not in row
        and row.get("environment_config_id") == config_id
        and not any(row.get(key) for key in unclear)
    }
    account = compute_root(manager.home, manager.asb).name if found else None
    return [handle for handle in found if found[handle] == account]


def look_again(manager, config_id, pauses):
    """One failed lookup must not leave the helper machine of a finished build in the way: a user of compute has no
    gateway that looks again later. The same check as `env gc --recheck HANDLE`, after each of these pauses."""
    from .compute_repeat import at_once, meanwhile

    end, said = time.monotonic() + CLEANUP_BUDGET_S, False
    with meanwhile("waiting for the end of the build's helper machine"), request_deadline(end):
        for pause in pauses:
            try:
                helpers = finished_helpers(manager, config_id)
            except (BridgeError, Timeout, OSError):
                helpers = None  # Unknown. Spend this pause before the next inventory.
            if helpers == [] or time.monotonic() + pause >= end:
                return
            if pause and not said:
                at_once("The build's helper machine has not ended yet; looking again for up to a minute")
                said = True
            time.sleep(pause)
            for handle in helpers or ():
                try:
                    manager.gc(recheck=handle)
                except (BridgeError, Timeout, OSError):  # Somebody else has just ended it, or it stays pending.
                    continue


def _end_helpers(asb, home, config_id):
    """Before a command reports a pending cleanup. A worker that waits for its start has a gateway that looks again."""
    from .env_access import Environments

    if _preparing.get() is None and hasattr(asb, "auth"):
        look_again(Environments(home, None, asb), config_id, CLEANUP_LOOKS_S)


def _report_publication(result, asb, config_id, cleanup=None, *, current=None):
    """A verified new deletion must not hide a predecessor that is still outstanding."""
    from .env_access import Environments, cleanup_report

    home = asb.auth.codex_home
    _end_helpers(asb, home, config_id)
    if cleanup and current:
        rows = Environments(home, None, asb).records()
        worker = next((worker for worker, row in rows.items() if row.get("environment_id") == current), None)
        cleanup = cleanup_report(rows[worker], worker, home=home) if worker else None
    if cleanup:
        result.update(
            status="published_cleanup_pending",
            cleanup=cleanup,
            suggested_action=cleanup["recovery"],
            next_call=cleanup["next_call"],
        )
    else:
        result.update(status="published", cleanup={"state": "released", "phase": "deleted"})
    predecessor = {}
    _show_cleanup(predecessor, asb, asb.auth.codex_home, config_id, exclude=current)
    if predecessor:
        result.update(
            status="published_cleanup_pending",
            previous_cleanup=predecessor["cleanup"],
            suggested_action=predecessor["suggested_action"],
            next_call=predecessor["next_call"],
        )


def _snapshot_result(out, build):
    out["build"] = build
    if "cleanup" in build:
        out["published"] = True
        for key in ("status", "cleanup", "previous_cleanup", "suggested_action", "next_call"):
            if key in build:
                out[key] = build[key]
    return out


def _finish_approval(service, pending, record, timeout_s, *, lease=None):
    """Resume only the journaled generation. The caller holds the profile publication lock."""
    from .container_lock import compute_root

    home = pending.parent.parent
    spec = replace(build_spec(), name=record.get("name", CONFIG_NAME))
    config_id = record["config"]
    if (
        record.get("account") != compute_root(home, service.asb).name
        or record.get("fingerprint") not in (spec.fingerprint, *RELEASE_FINGERPRINTS.values())
        or _pending_record(pending) != record
    ):
        raise CloudEnvConfigError(
            "Snapshot ownership or content changed. Resume the update with the original profile and bridge version."
        )
    request = dict(
        environment_config_id=config_id,
        draft_id=record["draft_id"],
        expected_revision=record["revision"],
        idempotency_key=record["generation"],
    )
    operation = record.get("operation")
    if not operation:
        from .env_access import Environments

        if lease is None or not Environments._bound_onboarding(lease):
            raise CloudEnvConfigError(
                "Approval lacks a lease receipt. Ask cloud support to check the original approval."
            )
        manager = Environments(home, None, service.asb)
        if manager.record(record["worker"]) != lease or not manager._reservation(lease).owns(record["worker"]):
            raise CloudEnvConfigError("Snapshot ownership changed. Ask cloud support to check the original approval.")
        # A lost reply can only be retried with the identical request and idempotency key.
        if "authorized_source" in record:
            _check_bake_source(record, service.read(config_id), spec)
        begin = service._call("BEGIN_ONBOARDING_APPROVAL", request, timeout=180.0)
        op = _field(begin, "operation") or {}
        operation = op.get("id")
        if (
            not isinstance(operation, str)
            or not operation
            or _field(op, "environment_id") not in (None, "", record["environment_id"])
        ):
            raise CloudEnvConfigError("Cannot verify the approval receipt. Run dot_bridge configuration update.")
        if _pending_record(pending) != record:
            raise CloudEnvConfigError("Pending snapshot changed. Check dot_bridge configuration verify.")
        # Keep a second, generation-bound receipt if the pending file write fails.
        lease["approval_operation"] = operation
        try:
            _store_snapshot(service.asb, lease)
        finally:
            if _pending_record(pending) != record:
                raise CloudEnvConfigError("Pending snapshot changed. Check dot_bridge configuration verify.")
            record = {**record, "operation": operation}
            _write_journal(pending, record)
    if not record.get("published_version"):
        try:
            op = service.wait_operation(operation, timeout_s=timeout_s, environment=record["environment_id"])
        except CloudEnvConfigError as exc:
            if _pending_record(pending) != record:
                raise
            if exc.details.get("approval_conflict"):
                if lease:
                    lease["approval_conflict"] = True
                    _store_snapshot(service.asb, lease)
                _write_journal(pending, {**record, "approval_conflict": True})
                raise
            if not exc.details.get("operation_failed"):
                raise
            before = exc.details.get("code") in {
                "MANAGED_ENVIRONMENT_OPERATION_FAILURE_CODE_APPROVAL_FAILED_BEFORE_SNAPSHOT",
                "MANAGED_ENVIRONMENT_OPERATION_FAILURE_CODE_PUBLISH_FAILED_BEFORE_SNAPSHOT",
            }
            if lease is not None:
                lease.update(approval_failed=True, approval_operation=operation)
                _store_snapshot(service.asb, lease)
            if before:
                _write_journal(pending, _preparation_record(record))
                raise CloudEnvConfigError(
                    "Approval failed before the snapshot. Run dot_bridge configuration update."
                ) from exc
            _write_journal(pending, {**record, "approval_failed": True})
            raise CloudEnvConfigError(
                "The snapshot outcome is uncertain. Ask cloud support to check the original approval."
            ) from exc
        if _field(op, "failure"):
            raise CloudEnvConfigError("Snapshot operation mismatch. Ask cloud support to check the original approval.")
    cfg = service.wait_ready(config_id, timeout_s=min(300, timeout_s))
    version = _field(cfg, "version_id")
    revision = _int(_field(cfg, "version_revision"))
    if (
        _identity_error(cfg, config_id)
        or cfg.get("name") != spec.name
        or not (_verify_worker if record["fingerprint"] != spec.fingerprint else verify)(cfg, spec)["ok"]
        or config_view(cfg)["fingerprint"] != record["fingerprint"]
        or version == record["base"]
        or (record.get("base_revision") is not None and revision != record["base_revision"] + 1)
        or record.get("published_version", version) != version
        or _pending_record(pending) != record
    ):
        raise CloudEnvConfigError(
            "Cannot attribute the ready version to this snapshot. Ask cloud support to check the original approval."
        )
    if lease is not None:
        from .env_access import Environments

        manager = Environments(home, None, service.asb)
        if manager.record(record["worker"]) != lease or not manager._reservation(lease).owns(record["worker"]):
            raise CloudEnvConfigError("Snapshot reservation changed. Run dot_bridge env gc.")
    # A crash at either write leaves the same operation available for reconciliation.
    committed = {**record, "published_version": version}
    _write_journal(pending, committed)
    if lease is not None:
        lease.pop("setup_error", None)
        lease.update(published=True, published_version=version, approval_operation=operation, state="cleanup_pending")
        _store_snapshot(service.asb, lease)
    if _pending_record(pending) != committed:
        raise CloudEnvConfigError("Pending snapshot changed. Check dot_bridge configuration verify.")
    if record.get("manifest"):
        path = home / ".dot_bridge" / "cloud-readiness.json"
        with FileLock(str(path) + ".lock"):
            history = _pending_record(path)
            if history.get("account") != record["account"]:
                history = {"account": record["account"]}
            history.setdefault("publications", {})[config_id] = dict(
                config=config_id,
                name=spec.name,
                version=version,
                revision=revision,
                recipe=hashlib.sha256(spec.install_script.encode()).hexdigest(),
                manifest=record["manifest"],
                **({"namespace_helper": record["namespace_helper"]} if "namespace_helper" in record else {}),
                **({"guest_inbox": record["guest_inbox"]} if "guest_inbox" in record else {}),
                **{key: record[key] for key in ("guest_inbox_core", "guest_files", "proxy_ca") if key in record},
            )
            _write_journal(path, history)
    try:
        retry_sharing_violation(pending.unlink, attempts=JOURNAL_ATTEMPTS)
    except OSError as exc:
        if compute_config_name(spec.name):
            raise _PublicationJournalPending("Run dot_bridge configuration update.") from exc
        raise
    clear_resolution_cache()
    return cfg


def _check_thread(asb, lease, *, before_approval=False):
    from .env_access import _environment_id

    tid = lease.get("onboarding_thread")
    reply = asb.read_thread(tid)
    thread = _field(reply, "thread")
    envs = _field(thread, "environments")
    values = envs.get("values") if isinstance(envs, dict) else envs
    if (
        not isinstance(thread, dict)
        or thread.get("id") != tid
        or (before_approval and reply.get("archived") is True)
        or any(
            part.get(k)
            for part in (reply, thread, envs)
            if isinstance(part, dict)
            for k in ("error", "has_more", "hasMore", "next_cursor", "nextCursor")
        )
        or (
            envs is not None
            and (not isinstance(values, list) or lease["environment_id"] not in {_environment_id(r) for r in values})
        )
        or (before_approval and envs is None and not lease.get("draft_thread_confirmed"))
    ):
        lease["identity_conflict"] = True
        raise CloudEnvConfigError("The onboarding thread changed. Ask cloud support to check the original draft.")
    return reply.get("archived") is True


def _check_onboarding(lease, reply):
    """Bind the exact draft read to the signed-in create receipt. Reject conflicting echoes."""
    cfg = _field(reply, "config") or {}
    draft = _field(cfg, "draft") or {}
    binding = dict(
        environment_config_id=lease["environment_config_id"],
        draft_id=lease.get("draft_id"),
        environment_id=lease.get("environment_id"),
        thread_id=lease.get("onboarding_thread"),
    )
    if (
        lease.get("identity_conflict")
        or not all(binding.values())
        or not isinstance(cfg, dict)
        or _identity_error(cfg, binding["environment_config_id"])
        or _field(cfg, "share_settings") != SHARE_PRIVATE
        or not isinstance(draft, dict)
        or draft.get("id") != binding["draft_id"]
        or any(
            part.get(spelling, value) != value
            for part in (reply, cfg, draft)
            for key, value in binding.items()
            for spelling in (key, key.split("_")[0] + "".join(x.title() for x in key.split("_")[1:]))
        )
        or _field(draft, "is_owner") is False
        or _int(_field(draft, "revision")) is None
        or lease.get("draft_revision", _int(_field(draft, "revision"))) != _int(_field(draft, "revision"))
        or lease.get("onboarding_binding", binding) != binding
    ):
        lease["identity_conflict"] = True
        raise CloudEnvConfigError("Onboarding identities conflict. Ask cloud support to check the original draft.")
    lease["onboarding_binding"] = binding
    lease["draft_revision"] = _int(_field(draft, "revision"))
    lease["draft_thread_confirmed"] = all(
        any(_field(part, k) == binding[k] for part in (reply, cfg, draft)) for k in ("thread_id", "environment_id")
    )


def _store_snapshot(asb, lease):
    from .env_access import Environments

    Environments(asb.auth.codex_home, None, asb)._store(lease["worker"], lease)


def observe_snapshot(asb, home, expected, name=None):
    """Read only the journaled operation. Never issue Begin or create a draft here.

    name selects compute's own scoped journal; None is the shared journal."""
    from .container_lock import compute_root
    from .env_access import RECOVERY_BUDGET_S

    def defer(_seconds):
        # One sample per tick. Never sleep holding cloud-config.lock.
        raise CloudEnvConfigError("Snapshot verification pending.")

    pending = _snapshot_pending(home, name)
    with FileLock(str(_publication_lock_path(home, name)), timeout=0):
        if (
            not expected.get("generation")
            or expected.get("account") != compute_root(home, asb).name
            or _pending_record(pending) != expected
        ):
            return False
        service = ConfigService(asb, sleep=defer)
        return bool(_resume_snapshot(service, pending, expected["config"], RECOVERY_BUDGET_S, observe=True))


def _resume_snapshot(service, pending, config_id, timeout_s, *, observe=False):
    from .env_access import Environments, cleanup_report

    record = _pending_record(pending)
    if "generation" not in record:
        return None
    if record.get("approval_failed") or record.get("approval_conflict"):
        raise CloudEnvConfigError(
            "The snapshot outcome is uncertain. Ask cloud support to check the original approval."
        )
    if (
        record.get("config") != config_id
        or not all(record.get(k) for k in ("account", "generation", "worker", "draft_id", "environment_id", "base"))
        or type(record.get("revision")) is not int
        or (record.get("base_revision") is not None and type(record["base_revision"]) is not int)
        or (record.get("published_version") and not record.get("operation"))
    ):
        raise CloudEnvConfigError("Snapshot receipt mismatch. Ask cloud support to check the original approval.")
    manager = Environments(pending.parent.parent, None, service.asb)
    worker = record["worker"]
    with manager._operation(worker):
        lease = manager.record(worker)
        if lease is None:
            from .container_lock import ContainerLock, compute_root

            slot = ContainerLock.compute(compute_root(manager.home, service.asb), config_id)
            if not slot.released(worker, worker):
                raise CloudEnvConfigError(
                    "Snapshot lease proof is missing. Ask cloud support to check the original approval."
                )
        if (
            lease
            and not lease.get("approval")
            and lease.get("approval_intent") == record["generation"]
            and not record.get("operation")
        ):
            # Dispatch follows the durable lease write. A crash before it left an editable draft.
            if _pending_record(pending) == record:
                _write_journal(pending, _preparation_record(record))
            raise CloudEnvConfigError("The build stopped before approval. Run dot_bridge env gc.")
        if lease is not None and (
            lease.get("worker") != worker
            or lease.get("mode") != "draft"
            or lease.get("approval") != record["generation"]
            or lease.get("onboarding_thread") != record.get("onboarding_thread")
            or lease.get("environment_config_id") != config_id
            or any(lease.get(k) != record[k] for k in ("account", "draft_id", "environment_id"))
            or not manager._reservation(lease).owns(worker)
        ):
            raise CloudEnvConfigError("Snapshot lease changed. Check dot_bridge env gc.")
        if lease and lease.get("approval_operation"):
            operation = lease["approval_operation"]
            if record.get("operation", operation) != operation or _pending_record(pending) != record:
                raise CloudEnvConfigError("Conflicting snapshot operation receipts.")
            if not record.get("operation"):
                record = {**record, "operation": operation}
                _write_journal(pending, record)
        if observe and not record.get("operation"):
            # A changed version alone does not identify the operation that produced it.
            return None
        try:
            cfg = _finish_approval(service, pending, record, timeout_s, lease=lease)
        except BaseException as exc:
            if not observe and lease and lease.get("approval_failed"):
                manager.settle(worker, lease, exc)
            raise
        if observe:
            # The independent lease pass will verify termination, even after a crash.
            return cfg
        build = {"published": True, "recovered": True, "config": config_view(cfg)}
        if lease:
            try:
                manager.settle(worker, lease)
            except (BridgeError, OSError, Timeout):
                build["cleanup"] = cleanup_report(lease, worker, home=manager.home)
        _report_publication(
            build, service.asb, config_id, build.get("cleanup"), current=(lease or {}).get("environment_id")
        )
        return cfg, build


OTHERS_RUN = "Machines and workers of other computers can run on it. What runs keeps its setup."
UPGRADE_NOTE = (
    "This configuration works. Its setup is from an older release. "
    f"Optional: run dot_bridge configuration update (usually 2 to 4 minutes). {OTHERS_RUN} "
    f"Releases before {SETUP_CHANGE[0]} cannot use it after that."
)


def _older_setups(spec):
    """The released setups from before the first release with the setup of this version. A later one needs no update."""
    known = list(RELEASE_FINGERPRINTS.values())
    return known[: known.index(spec.fingerprint)] if spec.fingerprint in known else known


def _upgrade_revision(cfg, spec, *, rebake=False):
    """Bind automatic consent to a published source, its owner-verified revision and this target."""
    checks = verify(cfg, spec)["checks"]
    fingerprint = config_view(cfg)["fingerprint"]
    version = _field(cfg, "version_id")
    if (
        cfg.get("name") != spec.name
        or cfg.get("draft") is not None
        or cfg.get("portals") not in (None, {}, {"ssh": True}, spec.portal_fields()["portals"])
        or not version
        # compute's own configuration holds only compute recipes, so any owned recipe is an eligible base there.
        or (
            not compute_config_name(spec.name)
            and fingerprint not in (*_older_setups(spec), *PREVIOUS_COMPUTE_RECIPES, spec.fingerprint)
        )
        or (checks["content_current"] and checks["portal_current"] and not rebake)
        or not all(v for k, v in checks.items() if k not in SETUP_CHECKS)
    ):
        return None
    values = [
        cfg["id"],
        spec.name,
        cfg.get("portals"),
        version,
        _field(cfg, "version_revision"),
        fingerprint,
        hashlib.sha256(str(_field(cfg, "install_script")).encode()).hexdigest(),
        hashlib.sha256(str(_field(cfg, "start_skill")).encode()).hexdigest(),
        hashlib.sha256(spec.install_script.encode()).hexdigest(),
        hashlib.sha256(spec.start_skill.encode()).hexdigest(),
    ]
    if inbox := _desired_inbox():
        values.append(inbox)
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _desired_inbox():
    from .compute_guest_bake import desired_digest

    return desired_digest()


def _desired_core():
    from .compute_guest_bake import desired_core_digest

    return desired_core_digest()


def _operator_ca():
    from .compute_guest_bake import _active, operator_ca

    contents = _active.get()
    return contents is not None and operator_ca(contents)


def _inbox_matches(record):
    """A plain verify accepts any proxy CA the publication pinned at bake time; an operator CA must match.

    Without --guest-inbox the CA is chosen from the build environment, so only the other guest inputs are
    compared (CMP-25). Receipts from before this rule carry no core digest and still need the full match."""
    desired = _desired_inbox()
    if desired is None or record.get("guest_inbox") == desired:
        return True
    return (
        not _operator_ca()
        and record.get("guest_inbox_core") is not None
        and record["guest_inbox_core"] == _desired_core()
    )


def _proxy_ca_receipt():
    from .compute_guest_bake import proxy_ca_receipt

    return proxy_ca_receipt()


def published_manifest(asb, home, cfg, spec, *, older=False):
    """`older`: also an image whose guest files are those of an earlier program. `compute up` works with it."""
    from .container_lock import compute_root

    history = _pending_record(home / ".dot_bridge" / "cloud-readiness.json")
    publications = history.get("publications", {})
    if not isinstance(publications, dict):
        raise CloudEnvConfigError("Invalid compute publication history.")
    record = publications.get(cfg.get("id"), {})
    if not isinstance(record, dict):
        raise CloudEnvConfigError("Invalid compute publication receipt.")
    if (
        history.get("account") == compute_root(home, asb).name
        and record.get("config") == cfg.get("id")
        and record.get("name") == cfg.get("name")
        and record.get("version") == _field(cfg, "version_id")
        and record.get("revision") is not None
        and str(record["revision"]) == str(_field(cfg, "version_revision"))
        and record.get("recipe") == hashlib.sha256(spec.install_script.encode()).hexdigest()
        and _HEX64.fullmatch(str(record.get("manifest", "")))
        and (older or _inbox_matches(record))
    ):
        return record
    return None


def _publication_source(cfg):
    revision = _int(_field(cfg, "version_revision"))
    version = _field(cfg, "version_id")
    if not _valid_id(cfg.get("id")) or revision is None or revision < 0 or not isinstance(version, str) or not version:
        return None
    return dict(config=cfg["id"], revision=revision, version=version, fingerprint=config_view(cfg)["fingerprint"])


def _resume_base(record, cfg, spec):
    source = record.get("authorized_source")
    base = record.get("bake_source")
    return (
        record.get("config") == cfg.get("id")
        and record.get("name") == spec.name
        and record.get("fingerprint") == spec.fingerprint
        and isinstance(source, dict)
        and source.get("config") == record["config"]
        and isinstance(source.get("version"), str)
        and bool(source["version"])
        and type(source.get("revision")) is int
        and source["revision"] >= 0
        and isinstance(source.get("fingerprint"), str)
        and bool(re.fullmatch("[a-f0-9]{16}", source["fingerprint"]))
        and isinstance(base, dict)
        and base == _publication_source(cfg)
        and (base == source or (base["revision"] == source["revision"] + 1 and base["version"] != source["version"]))
    )


def _check_bake_source(record, cfg, spec):
    if "authorized_source" in record and not _resume_base(record, cfg, spec):
        raise CloudEnvConfigError(
            "The authorized publication base changed. Verify the configuration for a fresh --if-release."
        )


def _preparation_record(record):
    return {
        key: record[key]
        for key in ("config", "fingerprint", "name", "authorized_source", "bake_source", "guest_inbox")
        if key in record and (key != "name" or "authorized_source" in record)
    }


def _update_snapshot(asb, service, spec, pending, wait, timeout_s, show_ids, expected_upgrade=None, *, named=False):
    config_id = service.named_id(spec.name)
    cfg = service.read(config_id)
    current = verify(cfg, spec)
    journal = _pending_record(pending)
    source = _publication_source(cfg)
    legacy_marker = journal.get("config") == config_id and "fingerprint" in journal and not journal.get("generation")
    # An occupied draft slot is reported as busy before any publication-source validation, so a caller
    # always gets the typed, retryable refusal (r17 M7). No update is dispatched either way.
    if hasattr(asb, "auth") and not pending.exists() and _slot_busy(asb, pending.parent.parent, cfg, config_id):
        raise _draft_busy(pending.parent.parent, asb, config_id)
    bound = (
        named
        or expected_upgrade is not None
        or "authorized_source" in journal
        or (legacy_marker and (source is not None or hasattr(asb, "auth")))
    )
    if (bound or hasattr(asb, "auth")) and source is None:
        raise CloudEnvConfigError("Missing publication source version or revision.")
    if bound and expected_upgrade is None:
        if not journal.get("generation"):
            if not _resume_base(journal, cfg, spec) or not current["ok"]:
                raise ValidationError("Verify the current configuration and supply a fresh --if-release.")
        elif journal.get("name", CONFIG_NAME) != spec.name or journal.get("config") != config_id:
            raise CloudEnvConfigError("Pending publication targets a different configuration.")
    rebake = current["ok"] and (
        (named and not published_manifest(asb, pending.parent.parent, cfg, spec))
        or (pending.exists() and not journal.get("generation"))
    )
    if expected_upgrade is not None and (
        (pending.exists() and (journal.get("generation") or journal.get("config") != config_id))
        or expected_upgrade != _upgrade_revision(cfg, spec, rebake=rebake)
    ):
        raise CloudEnvConfigError("The offered configuration changed. Run dot_bridge configuration verify.")
    if _identity_error(cfg, config_id) or cfg.get("name") != spec.name:
        raise CloudEnvConfigError("The selected config changed. Run dot_bridge configuration verify.")
    if not all(current["checks"][k] for k in ("private", "provider_caas", "no_secrets")):
        raise CloudEnvConfigError(
            "The worker config must be private, CAAS and free of secrets or runtime requirements. "
            "Correct the worker configuration in Codex settings."
        )
    if not wait and _pending_record(pending).get("generation"):
        raise ValidationError(
            "Resuming approval requires waiting. Run dot_bridge configuration update without --no-wait."
        )
    resumed = _resume_snapshot(service, pending, config_id, timeout_s)
    if resumed:
        cfg, build = resumed
        return _snapshot_result(
            {"updated": True, "config": config_view(cfg, show_ids=show_ids), "verify": verify(cfg, spec)}, build
        )
    content_matches = all(current["checks"][k] for k in ("content_current", "network_unrestricted", "portal_current"))
    from .env_access import Environments

    manager = Environments(pending.parent.parent, None, asb)
    if content_matches and current["checks"]["ready"] and not pending.exists() and not rebake:
        result = {"updated": False, "reason": "content already current", "verify": current}
        _end_helpers(asb, pending.parent.parent, config_id)
        _show_cleanup(result, asb, pending.parent.parent, config_id)
        return result
    from .container_lock import ContainerLock, compute_root, draft_mutex

    root = compute_root(pending.parent.parent, asb)
    with draft_mutex(root):
        if _pending_record(pending).get("config", config_id) != config_id:
            raise CloudEnvConfigError(
                "A different config has an unfinished snapshot. Check dot_bridge configuration verify."
            )
        _require_vacant(cfg)
        held = ContainerLock.compute(root, config_id).holder()
        if held and pending.exists():
            manager.check_legacy_snapshot(held, cfg, root)
        if held and (_field(cfg, "draft") or not manager.retiring(held, config_id, root)):
            raise _draft_busy(pending.parent.parent, asb, config_id)

        track_source = bound or source is not None
        marker = {"config": config_id, "fingerprint": spec.fingerprint}
        if track_source:
            marker.update(name=spec.name, authorized_source=source, bake_source=source if content_matches else None)
            if bound and expected_upgrade is None:
                marker = _marker(pending)

        def record_update():
            _write_journal(pending, marker)
            clear_resolution_cache()

        if content_matches:
            if track_source:
                _check_bake_source(marker, service.read(config_id), spec)
            if expected_upgrade is not None and expected_upgrade != _upgrade_revision(
                service.read(config_id), spec, rebake=rebake
            ):
                raise CloudEnvConfigError("The offered configuration changed before publication.")
            record_update()
        else:
            extra = {"authorized_source": source} if track_source and expected_upgrade is None else {}
            cfg = service.update(
                config_id, spec, expected_upgrade=expected_upgrade, before_write=record_update, **extra
            )
            if track_source:
                result = _publication_source(cfg)
                if (
                    not result
                    or result["config"] != config_id
                    or result["fingerprint"] != spec.fingerprint
                    or result["revision"] != source["revision"] + 1
                    or result["version"] == source["version"]
                    or cfg.get("name") != spec.name
                    or _pending_record(pending) != marker
                ):
                    raise CloudEnvConfigError(
                        "Cannot attribute the updated configuration. Verify it for a fresh --if-release."
                    )
                _write_journal(pending, {**marker, "bake_source": result})
    out = {"updated": True}
    if wait:
        service.wait_ready(config_id, timeout_s=timeout_s)
        cfg, build = _publish(service, config_id, spec, pending, timeout_s)
        _snapshot_result(out, build)
    else:
        out.update(
            status="publication_pending", publication_pending=True, action="Run dot_bridge configuration update."
        )
    out.update({"config": config_view(cfg, show_ids=show_ids), "verify": verify(cfg, spec)})
    return out


@contextmanager
def _build_limit(home, name, timeout_s):
    """The limit of one build, from the moment when it is its turn. A build that is stopped by it says what is left and
    which command goes on. What is left belongs to this name alone, so it stands in the way of no other build."""
    limit = _remaining(timeout_s)
    end = time.monotonic() + limit
    try:
        with request_deadline(end):
            yield
    except (BridgeError, Timeout) as exc:
        if time.monotonic() < end or isinstance(exc, _PublicationJournalPending):
            raise
        details = getattr(exc, "details", None) or {}
        pending = _snapshot_pending(home, name)
        record = _pending_record(pending)
        cleanup = details.get("cleanup")
        left = (
            "The service may still finish its snapshot"
            if record.get("generation")
            else "Its snapshot is not finished"
            if pending.exists()
            else "Nothing of it is left"
        )
        helper = f" Its helper machine {cleanup.get('worker')} has not ended yet." if cleanup else ""
        command = bake_recovery(home, name, record)["command"]
        spent = f"{round(limit / 60)} min" if limit >= 60 else f"{limit:.0f} s"
        raise CloudEnvConfigTimeout(
            f"The build of {name!r} was stopped after {spent}, the limit of one build. {left}.{helper} Other builds do "
            f"not wait for it. To go on with it, run {command}",
            details={**details, "reason": "build_limit", "next_call": command},
        ) from exc


def _create_compute(asb, service, home, spec, wait, timeout_s, show_ids, *, expected=None, verb="create"):
    """Create compute's private configuration once and publish its snapshot. Idempotent on a retry.

    An existing configuration is changed only by `update`; a supplied --if-release digest must equal the digest
    of the reread base (refused on mismatch, before the first write)."""
    named_config_target(spec.name)
    if not wait:
        raise ValidationError("Creating the compute configuration requires waiting for its publication.")
    pending = _snapshot_pending(home, spec.name)
    make_directory(pending.parent, parents=True, exist_ok=True)
    with (
        publication_lock(_publication_lock_path(home, spec.name), LINE_WAIT_S, spec.name),
        _build_limit(home, spec.name, timeout_s),
    ):
        _stage("making the configuration")
        existing = service.find_named(spec.name)
        if len(existing) > 1:
            raise CloudEnvConfigError("Several configurations share the compute name. Keep one.")
        created = not existing
        if created and hasattr(asb, "auth"):
            from .backend import DotsBackendClient
            from .env_access import _verified_computers

            with DotsBackendClient(asb.auth) as backend:
                _verified_computers(backend)
        cfg = _create_here(service, home, spec) if created else existing[0]
        config_id = cfg.get("id")
        if not _valid_id(config_id) or cfg.get("name") != spec.name or _field(cfg, "is_owner") is False:
            raise CloudEnvConfigError("The compute configuration is not an owned private configuration.")
        cfg = service.wait_ready(config_id, timeout_s=timeout_s)
        out = {"created": created, "name": spec.name}
        published = published_manifest(asb, home, cfg, spec)
        checks = verify(cfg, spec)["checks"]
        if expected is not None and expected != _upgrade_revision(cfg, spec, rebake=not published):
            raise CloudEnvConfigError(
                "The compute configuration changed since configuration verify offered this update. "
                "Run dot_bridge configuration verify again."
            )
        journal, intent, unfinished = publication_journal(home, spec.name, config_id)
        if journal != pending:
            # Hold both journal locks and check the binding again before moving a legacy receipt.
            with FileLock(str(_publication_lock_path(home, None)), timeout=_remaining(timeout_s)):
                if pending.exists() or publication_journal(home, spec.name, config_id) != (journal, intent, True):
                    raise _PublicationJournalPending("Run dot_bridge configuration update.")
                retry_sharing_violation(lambda: journal.rename(pending), attempts=JOURNAL_ATTEMPTS)
        if unfinished or not published or not verify(cfg, spec)["ok"]:
            if not intent.get("generation") and (_field(cfg, "environment_id") or _field(cfg, "thread_id")):
                raise CloudEnvBusyError("The compute configuration has a machine.", retry_after=120)
            if (
                _desired_inbox()
                and not unfinished
                and (cfg.get("draft") or (hasattr(asb, "auth") and _slot_busy(asb, home, cfg, config_id)))
            ):
                if not cfg.get("draft"):
                    raise _draft_busy(home, asb, config_id)
                raise CloudEnvBusyError(
                    "The compute draft is occupied. Retry the guest bake after retirement.", retry_after=120
                )
            if not all(checks[k] for k in ("owned", "private", "provider_caas", "no_secrets")):
                raise CloudEnvConfigError("The compute configuration must be owned, private, CAAS and secret-free.")
            if not created and verb == "create" and not (checks["content_current"] and checks["portal_current"]):
                raise CloudEnvConfigError(
                    "The compute configuration exists with other content. Run configuration verify, then "
                    "the update it offers."
                )
            if not (checks["content_current"] and checks["portal_current"]):
                from .container_lock import compute_root, draft_mutex

                with draft_mutex(compute_root(home, asb)):
                    fresh = service.read(config_id)
                    if (
                        _field(fresh, "environment_id")
                        or _field(fresh, "thread_id")
                        or (hasattr(asb, "auth") and _slot_busy(asb, home, fresh, config_id))
                    ):
                        if not (_field(fresh, "thread_id") or _field(fresh, "environment_id")):
                            raise _draft_busy(home, asb, config_id)
                        raise CloudEnvBusyError("The compute configuration is in use.", retry_after=120)
                    cfg = service.update(config_id, spec, expected_upgrade=expected)
                cfg = service.wait_ready(config_id, timeout_s=timeout_s)
            from .compute_guest_bake import BakeFailure

            # A new bake program changes the guest digest. Only a fresh guarded
            # offer can retarget an unsubmitted intent on the identical base.
            if (
                expected
                and intent
                and "generation" not in intent
                and _desired_inbox()
                and intent.get("guest_inbox") != _desired_inbox()
                and _resume_base(intent, cfg, spec)
                and _pending_record(pending) == intent
            ):
                _write_journal(pending, dict(intent, guest_inbox=_desired_inbox()))
            try:
                cfg, build = _publish(service, config_id, spec, pending, timeout_s)
            except BakeFailure as exc:
                from .env_access import _recovery_ref

                record = _pending_record(pending)
                if record.get("config") == config_id and record.get("name") == spec.name and "generation" not in record:
                    record["bake_failure"] = str(exc)[:960]
                    _write_journal(pending, record)
                    ref = _recovery_ref("snapshot", spec.name, record)
                    recovery = bake_recovery(home, spec.name, record)
                    exc.details["snapshot_recovery"] = dict(ref=ref, **recovery)
                    exc.args = (f"{exc} Publication pending ({ref}). Retry {recovery['command']}",)
                raise
            _snapshot_result(out, build)
            if publication_journal(home, spec.name, config_id)[2]:
                raise _PublicationJournalPending("Run dot_bridge configuration update.")
        out.update(config=config_view(cfg, show_ids=show_ids), verify=verify(cfg, spec))
        return out


def publication_way(name):
    """The words after `configuration` that go on with an unfinished publication of `name`."""
    if name == CONFIG_NAME:
        return ["update"]
    return ["pool", "update", name] if numbered_config_name(name) else ["update", "--compute-configuration", name]


def bake_recovery(home, name, record):
    from .owned_compute import _display_command

    argv = [launcher_command(), "--codex-home", str(home.resolve()), "configuration", *publication_way(name)]
    return dict(
        cause="guest_bake_failed" if record.get("bake_failure") else "publication_pending",
        blocking_cause=record.get("bake_failure") or "Snapshot bake has not published.",
        command=_display_command(argv)["action"],
    )


def _draft_busy(home, asb, config_id):
    from .slot_holders import draft_description

    return CloudEnvBusyError("The draft slot is occupied. " + draft_description(home, asb, config_id), retry_after=120)


def _slot_busy(asb, home, cfg, config_id):
    from .container_lock import ContainerLock, compute_root
    from .env_access import Environments

    root = compute_root(home, asb)
    held = ContainerLock.compute(root, config_id).holder()
    return bool(held and (_field(cfg, "draft") or not Environments(home, None, asb).retiring(held, config_id, root)))


def _bind_pending(pending: Path, spec: ConfigSpec, config_id: str | None, *, source=None, own: bool = False) -> None:
    """Record intent before create. Bind an interrupted create only after a verified read.

    `own`: the service named this configuration in its reply to our create. A later spawn may build it."""
    intended = {"fingerprint": spec.fingerprint}
    if inbox := _desired_inbox():
        intended["guest_inbox"] = inbox
    bound = {**intended, "config": config_id} if config_id else intended
    if pending.exists():
        data = read_shared(pending)
        try:
            record = json.loads(data) if data else intended
        except ValueError as exc:
            raise CloudEnvConfigError("Unreadable pending cloud update.") from exc
        if isinstance(record, dict):
            own = record.pop("own_create", False) is True or own
            # Another release stopped before its create. No configuration carries that setup.
            if record.keys() == {"fingerprint"} and record["fingerprint"] in RELEASE_FINGERPRINTS.values():
                record = intended
        if (
            isinstance(record, dict)
            and "authorized_source" in record
            and record.get("guest_inbox") == intended.get("guest_inbox")
            and all(record.get(k) == v for k, v in bound.items())
        ):
            return
        if record not in (intended, bound):
            raise CloudEnvConfigError("Pending snapshot differs from the live config. Retry configuration update.")
    if source is not None:
        bound.update(name=spec.name, authorized_source=source, bake_source=source)
    _write_journal(pending, {**bound, "own_create": True} if own and config_id else bound)
    clear_resolution_cache()


def _publish(service, config_id, spec, pending, timeout_s):
    """The caller holds the target journal lock for the whole publication."""

    def checked():
        cfg = service.read(config_id)
        _check_bake_source(_pending_record(pending), cfg, spec)
        if cfg.get("id") != config_id or cfg.get("name") != spec.name or not all(_worker_checks(cfg, spec).values()):
            raise CloudEnvConfigError("Snapshot identity or content changed. Check configuration verify.")
        if not verify(cfg, spec)["ok"]:
            raise CloudEnvConfigError(
                "This configuration has the setup of another release. Run dot_bridge configuration update.",
                details={"next_call": "dot_bridge configuration update"},
            )
        return cfg

    intent = _pending_record(pending)
    desired = _desired_inbox()
    if intent and desired is not None and intent.get("guest_inbox") != desired:
        raise CloudEnvConfigError(
            "Pending snapshot targets another guest inbox. Run dot_bridge configuration verify for fresh consent."
        )
    if resumed := _resume_snapshot(service, pending, config_id, timeout_s):
        return resumed
    if intent and intent.get("guest_inbox") != desired:
        raise CloudEnvConfigError("Rebuilding the pending snapshot requires the original guest inbox.")
    if hasattr(service.asb, "auth"):
        from .container_lock import ContainerLock, compute_root
        from .env_access import Environments, cleanup_report, create_unknown

        home = pending.parent.parent
        root = compute_root(home, service.asb)
        held = ContainerLock.compute(root, config_id).holder()
        if held and not Environments(home, None, service.asb).retiring(held, config_id, root):
            row = Environments(home, None, None).record(held.get("session")) or {}
            busy = _draft_busy(home, service.asb, config_id)
            if create_unknown(row):
                # The next step of this spawn is the open request of an earlier one.
                left = cleanup_report(row, held["session"])
                busy = CloudEnvBusyError(f"{busy} {left['recovery']}", retry_after=120)
                busy.details = {**busy.details, "cleanup": dict(left, worker=held["session"], outcome="unknown")}
            raise busy
    cfg = checked()
    source = _publication_source(cfg)
    journal = _pending_record(pending)
    if (
        journal.get("config")
        and "authorized_source" not in journal
        # The reply to our own create can come before the first version. Its content was checked just now.
        and journal.get("own_create") is not True
        and (source is not None or hasattr(service.asb, "auth"))
    ):
        raise CloudEnvConfigError("The pending publication lacks its base revision. Verify for a fresh --if-release.")
    if hasattr(service.asb, "auth") and source is None:
        raise CloudEnvConfigError("Missing publication source version or revision.")
    _bind_pending(pending, spec, config_id, source=source)
    _check_cancelled()
    if hasattr(service.asb, "auth"):
        return _run_snapshot(service.asb, config_id, timeout_s, service.sleep, service.clock, name=spec.name)
    expected = _pending_record(pending)
    result = build_snapshot(service.asb, config_id, timeout_s=timeout_s)
    cfg = checked()
    if json.loads(read_shared(pending)) != expected:
        raise CloudEnvConfigError("Pending snapshot changed during publication.")
    retry_sharing_violation(pending.unlink, attempts=JOURNAL_ATTEMPTS)
    clear_resolution_cache()
    return cfg, result


def _show_cleanup(result, asb, home, config_id, *, exclude=None):
    from .env_access import Environments, _recovery_ref, cleanup_report

    for worker, row in Environments(home, None, asb).records().items():
        if exclude and row.get("environment_id") == exclude:
            continue
        if row.get("environment_config_id") == config_id and row.get("state") == "cleanup_pending":
            cleanup = cleanup_report(row, worker, home=home)
            ref = _recovery_ref("lease", worker, row)
            cleanup.update(ref=ref, command=f'dot_bridge --codex-home "{home}" env gc --recheck {ref} --json')
            result.update(
                status="published_cleanup_pending" if row.get("published") else "cleanup_pending",
                cleanup=cleanup,
                suggested_action=cleanup["recovery"],
                next_call=cleanup["next_call"],
            )
            return


def cloudenv_command(asb: Any, home: Path, verb: str, **kwargs: Any) -> tuple[dict[str, Any], int]:
    """show | create | update | build | verify | select. Returns (payload, exit code).

    For compute's own configuration every recovery and retry suggestion names it (never the shared update)."""
    name = kwargs.get("config_name")
    try:
        out, code = _cloudenv_command(asb, home, verb, **kwargs)
    except BridgeError as exc:
        name_update_error(exc, name, home)
        raise
    return name_update_calls(out, name, home), code


def _cloudenv_command(
    asb: Any,
    home: Path,
    verb: str,
    *,
    value: str | int | None = None,
    wait: bool = True,
    timeout_s: float = 1800.0,
    show_ids: bool = False,
    expected_upgrade: str | None = None,
    config_name: str | None = None,
) -> tuple[dict[str, Any], int]:
    timeout_s = _remaining(timeout_s)
    if config_name is not None:
        # Before any service call: a named path never reaches the shared, offline or pool configurations.
        named_config_target(config_name)
        if verb not in ("create", "update", "verify"):
            raise ValidationError("--compute-configuration applies to configuration create, update and verify only.")
    service = ConfigService(asb)
    if verb == "pool":
        from .compute_repeat import phase
        from .container_lock import compute_root, draft_mutex

        if type(value) is not int or value < 1:
            raise ValidationError("pool add requires a positive count.")
        warning = "Creates configurations that stay until you delete them with dot_bridge configuration delete."
        root = compute_root(home, asb)
        created = []
        with draft_mutex(root):
            names = {c.get("name") for c in service.list()}
            spec = build_spec()
            number = 2
            for index in range(1, value + 1):
                while f"{POOL_PREFIX} {number}" in names:
                    number += 1
                name = f"{POOL_PREFIX} {number}"
                phase(f"making configuration {index} of {value}")
                created.append(_create_here(service, home, replace(spec, name=name)))
                names.add(name)
        if wait:
            for index, cfg in enumerate(created, 1):
                phase(f"waiting until configuration {index} of {value} is ready")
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
        requested = value.strip()
        clearing = requested.lower() == "default"
        if not clearing:
            candidate = _resolve_choice(asb, requested, "selected", home)
            if candidate.source == "fallback:base":
                raise CloudEnvConfigError(
                    f"Cannot select this config ({candidate.detail}). Run dot_bridge configuration select default."
                )
        path = write_selection(home, None if clearing else requested)
        clear_resolution_cache()
        selection = read_selection(home)
        if selection and _by_id(selection) and not show_ids and selection != BASE_CONFIG_ID:
            selection = short_hash(selection)
        effective = (
            resolve(asb, home, use_cache=False)
            if clearing or (bridge_env.get(ENV_OVERRIDE) or "").strip()
            else candidate
        )
        out = {"selection": selection, "file": str(path), "resolves_to": effective.public()}
        if effective.source == "fallback:base":
            out["status"] = "fallback"
        elif effective.source.startswith("env:"):
            out.update(status="overridden", suggested_action=f"Unset {ENV_OVERRIDE} to use the saved selection.")
        return out, 0
    spec = build_spec()
    if config_name is not None:
        spec = replace(spec, name=config_name)
        if verb in ("create", "update"):
            # compute's own configuration converges to the current sources, with consent bound to the base
            # verify offered when a digest is supplied. The shared configuration never changes here.
            try:
                out = _create_compute(
                    asb, service, home, spec, wait, timeout_s, show_ids, expected=expected_upgrade, verb=verb
                )
            except _PublicationJournalPending:
                return _cloudenv_command(asb, home, "verify", config_name=config_name, show_ids=show_ids)
            return out, 0
    if verb == "show":
        matches = service.find_named(spec.name)
        result = {
            "local": local_summary(spec),
            "live": [config_view(c, show_ids=show_ids) for c in matches],
        }
        try:
            result["resolves_to"] = resolve(asb, home, use_cache=False).public()
        except CloudEnvConfigError:
            if not _snapshot_pending(home).exists():
                raise
            result["resolves_to"] = None
        if len(matches) == 1:
            _show_cleanup(result, asb, home, matches[0].get("id"))
        if (result["resolves_to"] or {}).get("source") == "fallback:base":
            result["status"] = "fallback"
        if _snapshot_pending(home).exists():
            result.update(status="publication_pending", publication=_publication_view(home, result["live"]))
        return result, 0
    if verb in ("update", "build"):
        pending = _snapshot_pending(home)
        try:
            make_directory(pending.parent, parents=True, exist_ok=True)
            if verb == "build" and not wait:
                raise ValidationError("Build requires waiting. Run dot_bridge configuration build without --no-wait.")
            with (
                publication_lock(pending.parent / "cloud-config.lock", LINE_WAIT_S, spec.name, image=wait),
                _build_limit(home, spec.name, timeout_s),
            ):
                if verb == "build":
                    _, result = _publish(service, service.named_id(spec.name), spec, pending, timeout_s)
                    return result, 0
                return _update_snapshot(
                    asb,
                    service,
                    spec,
                    pending,
                    wait,
                    timeout_s,
                    show_ids,
                    expected_upgrade,
                    named=config_name is not None,
                ), 0
        except (Timeout, OSError) as exc:
            if pending.exists() and _pending_record(pending).get("generation"):
                raise CloudEnvConfigError(
                    "Snapshot bookkeeping is incomplete. Run dot_bridge configuration update.",
                    details=getattr(exc, "details", {}),
                ) from exc
            raise CloudEnvConfigError(
                "Could not record or lock the snapshot update. Run dot_bridge configuration verify."
            ) from exc
    if verb == "create":
        cfg, out = ensure_config(asb, home, wait=wait, timeout_s=timeout_s, line_s=LINE_WAIT_S)
        out.update({"created": config_view(cfg, show_ids=show_ids), "verify": _verify_worker(cfg, spec)})
        if not out.get("publication_pending") and not out["verify"]["ok"]:
            out.update(
                status="unverified",
                suggested_action="Run dot_bridge configuration verify.",
                next_call="dot_bridge configuration verify",
            )
            return out, 1
        if not out.get("status"):
            _show_cleanup(out, asb, home, cfg["id"])
        return out, 0
    config_id = service.named_id(spec.name)
    if verb == "verify":
        cfg = service.read(config_id)
        report = verify(cfg, spec)
        report["checks"]["id_match"] = cfg.get("id") == config_id and cfg.get("name") == spec.name
        if config_name is None:
            report["ok"] = all(_worker_checks(cfg, spec).values())
        report["ok"] = report["ok"] and report["checks"]["id_match"]
        marker, pending_receipt, report["publication_pending"] = publication_journal(home, config_name, config_id)
        # A check like the others, with what to do (GitHub issue 54: ok was false with every check true).
        report.setdefault("checks", {})["snapshot_published"] = not report["publication_pending"]
        if report["publication_pending"]:
            report["action"] = (
                "This snapshot is unfinished. Run `dot_bridge configuration update` before using this configuration."
            )
        report["ok"] = report["ok"] and not report["publication_pending"]
        rebake = False
        if config_name is not None and report["ok"]:
            publication = published_manifest(asb, home, cfg, spec)
            from .compute_guest_bake import inbox_args, older_image

            if (
                not publication
                and not inbox_args()
                and (before := published_manifest(asb, home, cfg, spec, older=True))
            ):
                if seen := older_image(before):
                    publication, report["guest_image"] = before, seen
            report["checks"]["manifest_published"] = bool(publication)
            if publication:
                report["manifest_sha256"] = publication["manifest"]
            else:
                rebake = True
                report["ok"] = False
        if not report["ok"] and (note := publisher(home, spec.name)) is not None:
            # An update offered now would only wait behind this one, or change what it publishes.
            action = publishing_text(spec.name, note) + " Run dot_bridge configuration verify again then."
            report.update(status="publishing", publishing=publishing_facts(spec.name, note), next_call=None)
            report.update(action=action, suggested_action=action)
            return report, 1
        if report["ok"]:
            if config_name is None:
                report["resolves_to"] = resolve(asb, home, use_cache=False).public()
            _show_cleanup(report, asb, home, config_id)
            if seen := report.get("guest_image"):
                from .compute_guest_bake import older_text
                from .owned_compute import _display_command

                args = [launcher_command(), "--codex-home", str(home.resolve()), "configuration", "update"]
                args += ["--compute-configuration", config_name]
                if revision := _upgrade_revision(cfg, spec, rebake=True):
                    args += ["--if-release", revision]
                    report.update(upgrade_available=True, upgrade_revision=revision)
                report.update(
                    action=f"{older_text(seen)} configuration update makes it current, in {COMPUTE_IMAGE_MINUTES} minutes.",
                    next_argv=args,
                    next_call=_display_command(args)["action"],
                )
                report["suggested_action"] = report["action"]
            elif revision := _upgrade_revision(cfg, spec):
                report.update(upgrade_available=True, upgrade_revision=revision, upgrade_note=UPGRADE_NOTE)
        else:
            report["status"] = "publication_pending" if report["publication_pending"] else "unverified"
            checks = report["checks"]
            if pending_receipt.get("generation"):
                from .env_access import RECHECK_S, _age, _recovery_ref

                # compute's scoped journal is a separate recovery target, keyed by its configuration name.
                ref = _recovery_ref(
                    "snapshot", config_name if marker != _snapshot_pending(home) else "", pending_receipt
                )
                report["snapshot_recovery"] = dict(
                    ref=ref,
                    age_s=_age(pending_receipt.get("created")),
                    next_check_s=RECHECK_S,
                    cause="publication_pending" if pending_receipt.get("operation") else "approval_receipt_pending",
                    command=f'dot_bridge --codex-home "{home}" env gc --recheck {ref} --json',
                )
            action, call = _publication_exit(pending_receipt, home)
            if not call:
                report.update(action=action, next_call=call)
            elif cfg.get("draft") is not None:
                report.update(
                    action="Finish the existing edit in Codex settings. Then run dot_bridge configuration verify.",
                    next_call=None,
                )
            elif not all(
                checks[k] for k in ("id_match", "id_format", "owned", "private", "provider_caas", "no_secrets")
            ):
                report.update(
                    action="Check the named configuration and its ownership in Codex settings.", next_call=None
                )
            else:
                report.setdefault(
                    "action", "The worker configuration needs an update. Run dot_bridge configuration update."
                )
                report["next_call"] = "dot_bridge configuration update"
                report["differences"] = [
                    label
                    for field, label in (
                        ("install_script", "installer"),
                        ("start_skill", "start skill"),
                        ("cwd", "working directory"),
                    )
                    if str(_field(cfg, field) or "").replace("\r\n", "\n") != getattr(spec, field).replace("\r\n", "\n")
                ]
                if not checks["network_unrestricted"]:
                    report["differences"].append("network policy")
                needs_consent = (
                    pending_receipt.get("config") == config_id
                    and not pending_receipt.get("generation")
                    and (
                        not _resume_base(pending_receipt, cfg, spec)
                        or (_desired_inbox() and pending_receipt.get("guest_inbox") != _desired_inbox())
                    )
                )
                if (not report["publication_pending"] or needs_consent) and (
                    revision := _upgrade_revision(cfg, spec, rebake=rebake or needs_consent)
                ):
                    report.update(upgrade_available=True, upgrade_revision=revision)
                    if needs_consent:
                        report["action"] = "The publication base needs fresh consent."
                        report["next_call"] = f"dot_bridge configuration update --if-release {revision}"
                elif report["differences"] and not report["publication_pending"]:
                    report["action"] = (
                        "Review changed "
                        + ", ".join(report["differences"])
                        + " before manually running dot_bridge configuration update. This replaces custom content."
                    )
            if config_name is not None:
                from .owned_compute import _display_command

                args = [launcher_command(), "--codex-home", str(home.resolve()), "configuration"]
                if report.get("upgrade_available"):
                    args += [
                        "update",
                        "--compute-configuration",
                        config_name,
                        "--if-release",
                        report["upgrade_revision"],
                    ]
                elif (
                    pending_receipt.get("config") == config_id
                    and pending_receipt.get("fingerprint") == spec.fingerprint
                    and pending_receipt.get("name", spec.name) == spec.name
                    and (pending_receipt.get("generation") or _resume_base(pending_receipt, cfg, spec))
                    and verify(cfg, spec)["ok"]
                ):
                    args += ["update", "--compute-configuration", config_name]
                else:
                    args += ["verify", "--compute-configuration", config_name]
                from .compute_guest_bake import inbox_args

                args += inbox_args()
                report["next_argv"] = args
                report["next_call"] = _display_command(args)["action"]
                report["action"] = (
                    "Guarded configuration update available."
                    if report.get("upgrade_available")
                    else "The named configuration needs inspection."
                )
            report["suggested_action"] = report["action"]
        return report, 0 if report["ok"] else 1
    raise ValidationError(f"Unknown configuration verb {verb!r}.")


# --- bridge-side bootstrap ---

BOOTSTRAP_DIR = "$HOME/.local/state/dot-bridge-cloud-worker"
# Older worker recipes emit these steps. Compute publication also verifies the actual baked executables.
REQUIRED_STEPS = "payload shell-env git tailbridge skills agents-md rg fd jq yq shellcheck ninja cmake soar go rust"
# Validate inside the detached runner before stamping. Old stamps also need
# validation because the wrapper can return success after a failed step.
BOOTSTRAP_START = r"""set -eu
d=$HOME/.local/state/dot-bridge-cloud-worker
mode=$1; run=$2; want=$3; script=/tmp/dot-bridge-cw-$run.sh
mkdir -p "$d"
exec 9>"$d/bootstrap.lock"
flock -n 9 || { echo STATE=running; exit 1; }
# 0.1.5 wrote a pid file, and the saved image keeps it. A new container gives that number to another process.
if [ -f "$d/bootstrap.pid" ]; then
  old=$(cat "$d/bootstrap.pid")
  if [ "$old" != "$$" ] && python3 - "$old" "$d" <<'PID_CHECK'
import os, sys
pid, state = sys.argv[1:]
if not pid.isascii() or not pid.isdigit():
    sys.exit(1)
try:
    with open("/proc/" + pid + "/cmdline", "rb") as proc:
        args = proc.read().rstrip(b"\0").split(b"\0")
except OSError:
    sys.exit(1)
script = b"/tmp/dot-bridge-cw-install.sh"
shell = os.path.basename(args[0]) == b"sh"
runner = args[1:2] == [b"-c"] and len(args) >= 4
legacy = runner and args[3:5] == [b"_", os.fsencode(state)] and args[2].startswith(
    b'echo $$ > "$1/bootstrap.pid"; sh ' + script + b" "
)
sys.exit(0 if shell and (args[1:2] == [script] or (runner and args[3] == script) or legacy) else 1)
PID_CHECK
  then echo STATE=running; exit 1; fi
  rm -f "$d/bootstrap.pid"
fi
echo "$want  $script" | sha256sum -c --quiet >/dev/null 2>&1 || { echo STATE=bad_script; exit 3; }
check='import json, sys
setup = json.load(open(sys.argv[1]))["setup"]
sys.exit(0 if setup["steps_failed"] == [] and set(sys.argv[2].split()) <= set(setup["steps_ok"]) else 1)'
steps='@STEPS@'
if [ "$mode" = reuse ] && [ "$(cat "$d/script.sha256" 2>/dev/null)" = "$want" ] &&
   python3 -c "$check" "$d/setup.json" "$steps" 2>/dev/null; then
    printf '%s %s 0\n' "$run" "$want" > "$d/bootstrap.rc"
    rm -f "$script"
    echo STATE=current; exit 0
fi
rm -f "$d/bootstrap.rc" "$d/setup.json" "$d/script.sha256"
setsid -f sh -c '
  sh "$6" 9>&- > "$1/bootstrap.out" 2>&1
  rc=$?
  rm -f "$6"
  if [ "$rc" = 0 ]; then
    python3 -c "$3" "$1/setup.json" "$4" && echo "$2" > "$1/script.sha256" || rc=1
  fi
  echo "$5 $2 $rc" > "$1/bootstrap.tmp" && mv "$1/bootstrap.tmp" "$1/bootstrap.rc"
' _ "$d" "$want" "$check" "$steps" "$run" "$script" < /dev/null > /dev/null 2>&1
echo STATE=started
""".replace("@STEPS@", REQUIRED_STEPS)
BOOTSTRAP_POLL = r"""set -eu
d=$HOME/.local/state/dot-bridge-cloud-worker
exec 9>"$d/bootstrap.lock"
flock -n 9 || { echo RC=; exit 0; }
if [ -f "$d/bootstrap.rc" ]; then
    read -r run digest rc < "$d/bootstrap.rc"
    echo "RC=$rc"; echo "RUN=$run $digest"; echo FACTS; cat "$d/setup.json"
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

    t0 = clock()
    end = t0 + _remaining(timeout_s)

    def remaining():
        left = end - clock()
        if current_deadline() is not None:
            left = min(left, current_deadline() - time.monotonic())
        if left <= 0:
            raise CloudEnvConfigTimeout(
                "Timed out waiting for the install script. Check dot_bridge configuration verify."
            )
        return left

    env = EnvService(asb)
    mode = "reuse" if install_script is None else "install"
    if install_script is None:
        spec = asb.unary(
            wire.table("asb.methods")["READ_ENVIRONMENT_SPEC"],
            {"environment_id": env_id},
            timeout=min(60.0, remaining()),
        )
        spec = _field(spec, "spec") if isinstance(_field(spec, "spec"), dict) else {}
        install_script = _field(spec, "install_script")
    if not isinstance(install_script, str) or not install_script:
        raise CloudEnvConfigError(
            "The environment has no install script to run. Check dot_bridge configuration verify."
        )
    digest = hashlib.sha256(install_script.encode("utf-8")).hexdigest()
    run = uuid.uuid4().hex
    env.write_file(
        env_id, f"/tmp/dot-bridge-cw-{run}.sh", install_script.encode("utf-8"), timeout=min(300, remaining())
    )
    res = env.execute(
        env_id,
        ["sh", "-c", BOOTSTRAP_START, "cwb", mode, run, digest],
        cwd="/tmp",
        timeout_ms=60_000,
        rpc_timeout=min(60, remaining()),
    )
    state = res["stdout"].strip().removeprefix("STATE=")
    if state == "bad_script":
        raise CloudEnvConfigError("The install script was damaged in transfer. Retry the build.")
    if state == "running":
        raise CloudEnvConfigError("An installer is still running in this container. Wait one minute, then retry.")
    if (
        res.get("exit_code") != 0
        or res["stdout"].strip() not in ("STATE=started", "STATE=current")
        or (mode == "install" and state != "started")
    ):
        raise CloudEnvConfigError("Cannot confirm installer startup. Check the setup log before retrying the build.")
    while True:
        poll = env.execute(
            env_id, ["sh", "-c", BOOTSTRAP_POLL], cwd="/tmp", timeout_ms=30_000, rpc_timeout=min(30, remaining())
        )
        out = poll["stdout"]
        if poll.get("exit_code") != 0 or not out.startswith("RC="):
            raise CloudEnvConfigError("Cannot read installer results. Check the setup log before retrying the build.")
        rc_line = out.splitlines()[0][3:]
        if rc_line:
            if out.splitlines()[1:3] != [f"RUN={run} {digest}", "FACTS"]:
                raise CloudEnvConfigError("The installer receipt does not match this run. Retry the build.")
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
                "exit_code": _int(rc_line),
                "seconds": round(clock() - t0, 1),
                "setup": facts.get("setup", {}),
                "tailbridge": facts.get("tailbridge", {}),
            }
            _require_setup(result)
            return result
        if clock() >= end:
            raise CloudEnvConfigTimeout("Timed out waiting for the install script.", details={"state": state})
        sleep(min(interval_s, remaining()))


def _require_setup(boot):
    setup = boot.get("setup")
    if (
        type(boot.get("exit_code")) is not int
        or boot["exit_code"] != 0
        or not isinstance(setup, dict)
        or setup.get("steps_failed") != []
        or not isinstance(setup.get("steps_ok"), list)
        or not all(step in setup["steps_ok"] for step in REQUIRED_STEPS.split())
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
def _snapshot_lease(asb, config_id, name=CONFIG_NAME):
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
    row = dict(
        mode="draft",
        worker=worker,
        snapshot=True,
        created=time.time(),
        state="starting",
        account=root.name,
        create_intent=False,
    )
    if owner := _setup_owner.get():
        row["setup_owner"] = short_hash(owner, 64)
    with DotsBackendClient(asb.auth) as backend:
        manager = Environments(home, backend, asb)
        failure = None
        with manager._operation(worker):
            try:
                with draft_mutex(root):
                    slot = manager._claim(None, worker, row, root, [config_id])
                _stage("starting the helper machine")
                service = ConfigService(asb)
                cfg = service.read(config_id)
                if _field(cfg, "draft") is not None:
                    raise CloudEnvBusyError("The selected configuration has a draft.", retry_after=120)
                if cfg.get("id") != config_id or cfg.get("name") != name or not verify(cfg, build_spec())["ok"]:
                    raise CloudEnvConfigError("Cannot verify the selected snapshot configuration.")
                _check_bake_source(
                    _pending_record(_snapshot_pending(home, name)), cfg, replace(build_spec(), name=name)
                )
                row["config_name"] = cfg["name"]
                try:
                    manager._create(None, row, lambda: manager._store(worker, row))
                except AsbRpcError as exc:
                    from .asb import rejected_before_commit

                    if rejected_before_commit(exc):
                        row["create_intent"] = False
                    if exc.status_code == 409 and str(exc.rpc_code).upper() in ("10", "ABORTED") and not exc.__cause__:
                        row["create_intent"] = False
                        service.read(config_id)
                        raise CloudEnvBusyError(
                            "The server refused this draft. Run dot_bridge configuration show.", retry_after=5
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
                # The end of the helper machine frees the slot for the next build, so it has a time of its own: after
                # the limit of the build every request would fail at once.
                _stage("ending the helper machine")
                cleanup = _cleanup_context.get()
                try:
                    with own_deadline(time.monotonic() + SETTLE_S):
                        manager.settle(worker, row, failure, None if cleanup is None else cleanup.run)
                except Exception:
                    if not row.get("published"):
                        raise
                    from .env_access import cleanup_report

                    row["cleanup"] = cleanup_report(row, worker, home=manager.home)


def build_snapshot(asb: Any, config_id: str, *, timeout_s: float = 1800.0, sleep=time.sleep, clock=time.monotonic):
    if hasattr(asb, "auth"):
        home = asb.auth.codex_home
        marker = _snapshot_pending(home)
        service = ConfigService(asb, sleep=sleep, clock=clock)
        with (
            request_deadline(time.monotonic() + _remaining(timeout_s)),
            _setup_lock(marker.parent / "cloud-config.lock", timeout_s),
        ):
            return _publish(service, config_id, build_spec(), marker, timeout_s)[1]
    return _run_snapshot(asb, config_id, timeout_s, sleep, clock)[1]


def _run_snapshot(asb, config_id, timeout_s, sleep, clock, *, name=CONFIG_NAME):
    with _snapshot_lease(asb, config_id, name) as lease:
        cfg, result = _build_snapshot(asb, config_id, lease, timeout_s=timeout_s, sleep=sleep, clock=clock)
    if lease:
        _report_publication(result, asb, config_id, lease.get("cleanup"), current=lease.get("environment_id"))
    return cfg, result


def _build_snapshot(
    asb: Any,
    config_id: str,
    lease,
    *,
    timeout_s: float = 1800.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Bake the install into a new ready version, so each worker container starts with it.

    Measured 2026-12-14: the platform never runs `install_script` itself for these forks, and a config
    draft cannot take the asynchronous (snapshot) approval without an onboarding environment. The path
    uses a dedicated onboarding thread. The bridge installs in its environment and approves the snapshot.
    Settlement completes approval with that thread, archives it and verifies deletion independently."""
    service = ConfigService(asb, sleep=sleep, clock=clock)
    before = dict(service.read(config_id)) if lease is None else None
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
            status = environments.status(env_id, timeout=_remaining(min(30, end - clock())))
            if status.get("failure") == "caas_session_limit_reached":
                raise CloudEnvBusyError("Cloud session limit reached.")
            if status.get("failure") or status["phase"] in PHASE_STOPPED:
                raise CloudEnvConfigError("The onboarding environment failed to start.")
            if status["status"] == "connected" and status["phase"] == "running":
                break
            if clock() >= end:
                raise CloudEnvConfigError("The onboarding environment never came up.")
            service.sleep(_remaining(min(15.0, end - clock())))
        _check_cancelled()
        spec = replace(build_spec(), name=(lease or {}).get("config_name", CONFIG_NAME))
        if lease:
            marker = _marker(_snapshot_pending(asb.auth.codex_home, spec.name))
            onboarding = service._call("READ_ONBOARDING", {"environment_config_id": config_id, "draft_id": draft_id})
            _check_onboarding(lease, onboarding)
            _check_thread(asb, lease, before_approval=True)
            before = dict(service.read(config_id))
            _check_bake_source(marker, before, spec)
            specific_base = _field(_field(_field(onboarding, "config"), "draft"), "base_version_id")
            if "authorized_source" in marker and specific_base != _field(before, "version_id"):
                raise CloudEnvConfigError("The onboarding draft belongs to a different publication base.")
            if (
                marker.get("config") != config_id
                or marker.get("fingerprint") != spec.fingerprint
                or marker.get("generation")
                or not verify(before, spec)["ok"]
            ):
                raise CloudEnvConfigError("Snapshot content changed. Check dot_bridge configuration verify.")
        _stage("installing the tools")
        boot = bootstrap(
            asb,
            env_id,
            install_script=spec.install_script,
            timeout_s=_remaining(min(900, t0 + timeout_s - clock())),
            sleep=service.sleep,
            clock=clock,
        )
        _require_setup(boot)
        from .compute_guest_bake import image_files, inject

        _stage("adding the guest inputs")
        helper = inject(environments, lease, config_id)
        _stage("checking the installed files")
        manifest = guest_manifest(environments, env_id) if lease is not None else None
        _stage("taking the snapshot")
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
        if lease is not None:
            pending = _snapshot_pending(asb.auth.codex_home, spec.name)
            _check_onboarding(lease, draft)
            _check_thread(asb, lease, before_approval=True)
            base = _field(before, "version_id")
            info = _field(cfg, "draft") or {}
            if (
                revision is None
                or not base
                or _identity_error(before, config_id)
                or not verify(before, spec)["ok"]
                or before.get("name") != spec.name
                or _identity_error(cfg, config_id)
                or info.get("id") != draft_id
                or _field(cfg, "thread_id") not in (None, lease["onboarding_thread"])
                or _field(cfg, "environment_id") not in (None, env_id)
                or _field(info, "base_version_id") != base
                or _field(info, "environment_id") not in (None, env_id)
                or _marker(pending) != marker
            ):
                raise CloudEnvConfigError("Snapshot draft changed. Check dot_bridge configuration verify.")
            if "authorized_source" in marker:
                _check_bake_source(marker, service.read(config_id), spec)
            record = dict(
                marker,
                name=spec.name,
                manifest=manifest,
                **({"namespace_helper": helper} if helper else {}),
                **({"proxy_ca": proxy_ca} if (proxy_ca := _proxy_ca_receipt()) else {}),
                **({"guest_inbox_core": core, "guest_files": image_files()} if (core := _desired_core()) else {}),
                generation=req["idempotency_key"],
                created=time.time(),
                onboarding_thread=lease["onboarding_thread"],
                worker=lease["worker"],
                account=lease["account"],
                draft_id=draft_id,
                environment_id=env_id,
                revision=revision,
                base=base,
                base_revision=_int(_field(before, "version_revision")),
            )
            # A crash before both writes cannot have dispatched anything.
            lease["approval_intent"] = record["generation"]
            _store_snapshot(asb, lease)
            _write_journal(pending, record)
            lease["approval"] = record["generation"]
            _store_snapshot(asb, lease)
            after = _finish_approval(service, pending, record, timeout_s, lease=lease)
        else:
            begin = service._call("BEGIN_ONBOARDING_APPROVAL", req, timeout=180.0)
            op = _field(begin, "operation") if isinstance(_field(begin, "operation"), dict) else {}
            if not op.get("id"):
                raise CloudEnvConfigError("BeginOnboardingDraftApproval returned no operation.")
            service.wait_operation(str(op["id"]), timeout_s=timeout_s)
            after = service.wait_ready(config_id, timeout_s=300.0)
        published = _field(after, "version_id") != _field(before, "version_id")
        if not published:
            raise CloudEnvConfigError("The snapshot operation succeeded but no new version was published.")
        return after, {
            "published": True,
            "seconds": round(clock() - t0, 1),
            **({"namespace_helper": helper} if helper else {}),
            **({"proxy_ca": proxy_ca} if (proxy_ca := _proxy_ca_receipt()) else {}),
            "install": {k: boot.get(k) for k in ("exit_code", "seconds", "setup", "tailbridge")},
            "skipped_root_steps": [] if boot["setup"].get("as_root") else ["apt", "sudo", "profile-d"],
            "config": config_view(after),
        }
    finally:
        if lease is None and not published:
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
