# SPDX-License-Identifier: 0BSD
"""Opt-in tailnet nodes for managed-container Dot workers (`worker_spawn ... environment=managed tailnet=true`,
`dot_bridge tailnet join --worker KEY`).

Lifecycle, all driven from this PC through agent-free EnvironmentService calls (no model turn sees a key):

1. probe + install: the pinned tailbridge standalone (commit + sha256) installs a rootless, ephemeral,
   userspace node under `$HOME/.dtn` with `--no-login`. It runs under `setsid -w`: the platform kills the
   session of each ExecuteCommand about 1-2 minutes after it returns, so a daemon left in that session
   dies (measured 2026-12-14; the killed processes stay as zombies because PID 1 never reaps).
2. stock DERP over WebSocket: the egress proxy passes only WebSocket upgrades (`Upgrade: DERP` gets 426),
   so `TS_DEBUG_DERP_WS_CLIENT=true` (tailbridge `--derp-ws-stock` when the pinned copy has it).
3. rootless Tailscale SSH: the sandbox gives the process an empty supplementary group list while the
   account database lists the primary group, and an unprivileged incubator may not call setgroups; an
   `id -Gz` helper reports the real process groups (tailbridge does this itself when the pin has it).
4. mint: use a local API token or OAuth client to mint one ephemeral, pre-authorized, single-use tagged key.
5. inject + join: EnvironmentService/WriteFile into a private directory, `tailscale up --auth-key=file:`,
   the key file is removed in the same command (and by a detached timer if that command is cut short).
6. health: the node reports Running with exactly the tag; this PC sees it online.
7. teardown (close, gc, `tailnet leave`): logout + stop in the container, then the API deletes the device
   and the bridge verifies a 404, no tagged device with that node id, and this PC no longer listing it.
8. reaper: only confirmed offline nodes of closed workers with matching receipts qualify.

Persisted state (the worker registry row's `tailnet` field) holds hashes only: no key, secret, tailnet
name, address, node id or hostname is printed, logged or stored.
"""

from __future__ import annotations

import datetime as dt
import functools
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from filelock import Timeout

from .windows_console import BACKGROUND
from .profile_locks import FileLock
from .analytics import _ensure_private_dir
from .cloud_env import EnvService
from .errors import BridgeError, ValidationError, redact_text
from .registry import process as bridge_env
from .worker_plane import ACTIVE_STATES, WorkerRegistry

TAG_DEFAULT = "tag:dot-cloud-workers"
# PodUtils/pods b91b501: the head of PRs #14 and #15 (sealed-runner supervision under setsid, the rootless
# SSH groups helper, --derp-ws-stock, cloud --auth-key-file), the `tailbridge` row of
# cloud_worker/pins.tsv. Override both with DOT_BRIDGE_TAILBRIDGE_COMMIT and DOT_BRIDGE_TAILBRIDGE_SHA256.
TAILBRIDGE_PINNED_REF = "b91b50123aabc66d5d3cee8f389f3b93fb571560"
TAILBRIDGE_PINNED_SHA256 = "7a09bf9eb0848f5422499078823dfa15423090af9eb5c5fdba271bd6ce911f75"
# PodUtils/pods main c8deb01 (v0.4.0-beta.25 / tailscale-ws-1.106.5.6), the `tailbridge-fallback` row: used
# only when the primary cannot be fetched or verified; the bridge then adds its own workarounds (the DERP
# WebSocket knob and the id helper). The join reports which pin it used.
TAILBRIDGE_FALLBACK_PINNED_REF = "c8deb01374efc59e34ea66dbe5e7d4c2468f494e"
TAILBRIDGE_FALLBACK_PINNED_SHA256 = "1fb93072b6bac3c9372dd7c5461f8588ac1534f86ad78d1da53bf68be46ed686"
TAILBRIDGE_URL = "https://raw.githubusercontent.com/PodUtils/pods/{commit}/scripts/tailbridge"
# Use stock Tailscale control unless the operator explicitly selects a relay.
CONTROL_RELAY_DEFAULT = None
API_BASE = "https://api.tailscale.com/api/v2"
KEY_EXPIRY_S = 300
JOIN_TIMEOUT_MS = 240_000
INSTALL_TIMEOUT_MS = 420_000
HEALTH_WAIT_S = 60.0
# The reaper leaves a tagged device alone while it is this young or was seen this recently.
REAP_GRACE_S = 600.0
HASH_LEN = 16
WINDOWS_CLI = r"C:\Program Files\Tailscale\tailscale.exe"
STATES = ("joining", "joined", "failed", "left", "leave_unverified")
# Reads of the node's status before an idempotent join decides the node is stale; a read that keeps
# failing leaves the node alone (unknown is never treated as stale).
STATUS_ATTEMPTS = 3
STATUS_RETRY_S = 2.0
# Join and leave for one worker are serialized by a per-worker file lock. A join holds it for the whole
# install; a leave waits this long, then records a leave request that the join honours when it ends.
JOIN_LOCK_WAIT_S = 5.0
LEAVE_LOCK_WAIT_S = 15.0
# Attempts to find the node this join created in the API listing (control may list it a moment late).
OWNERSHIP_ATTEMPTS = 3

# --- typed errors ---


class TailnetUnavailable(BridgeError):
    """Tailnet is not possible here (configuration, environment or egress); `details.reason` says why."""

    code = "tailnet_unavailable"

    def __init__(self, reason: str, message: str | None = None) -> None:
        super().__init__(message or f"Tailnet unavailable: {reason}.", details={"reason": reason})
        self.reason = reason


class TailnetJoinFailed(BridgeError):
    code = "tailnet_join_failed"

    def __init__(self, step: str, message: str | None = None) -> None:
        super().__init__(message or f"Tailnet join failed at step {step}.", details={"step": step})
        self.step = step


class TailnetLeaveUnverified(BridgeError):
    code = "tailnet_leave_unverified"


class TailnetCredentialError(TailnetUnavailable):
    """File errors already include the detected kind and the recovery call."""

    _tailnet_explained = True


class TailnetAuthKey(TailnetCredentialError):
    code = "tailnet_credential_auth_key"

    def __init__(self) -> None:
        super().__init__(
            self.code,
            "An auth key can only join devices. It cannot list or delete devices, so we cannot verify teardown. "
            "Open Tailscale Settings, then Keys, then Generate access token. "
            "For OAuth, open Trust credentials, then Credential, then OAuth, then Generate credential. "
            "Run dot_bridge tailnet setup --tailscale-credential-file FILE.",
        )


_KINDS = {
    "api_key": "API access token",
    "oauth": "OAuth client",
    "auth_key": "Auth key",
    "none": "No credential",
    "unknown": "Unknown credential",
    "unreadable": "Unreadable credential",
}
_SETUP = "Run dot_bridge tailnet setup --tailscale-credential-file FILE."


def explain_error(
    exc: BridgeError, source: TailnetConfig | str, next_step: str = "Run dot_bridge tailnet status."
) -> None:
    """Keep the original exception type, reason and step for lifecycle consumers."""
    if not getattr(exc, "_tailnet_explained", False):
        kind = source if isinstance(source, str) else source.credential_kind()
        cause = str(exc).rstrip()
        if not cause.endswith((".", "!", "?")):
            cause += "."
        if getattr(exc, "step", None) == "control_plane_blocked" or getattr(exc, "reason", None) == "not_joined":
            next_step = "Run dot_bridge tailnet join --worker NAME --tailscale-credential-file FILE."
        exc.args = (f"{cause} Credential: {_KINDS[kind]}. {next_step}",)
        exc._tailnet_explained = True


def _worker_errors(method):
    @functools.wraps(method)
    def call(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except BridgeError as exc:
            explain_error(exc, self._api_kind or self.config)
            raise

    return call


def sha(value: str, n: int = HASH_LEN) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:n]


def _now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z")


def _parse_iso(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


# --- configuration ---


@dataclass(frozen=True)
class TailnetConfig:
    oauth_file: Path | None = field(default=None, repr=False)
    tag: str = TAG_DEFAULT
    tailbridge_commit: str = TAILBRIDGE_PINNED_REF
    tailbridge_sha256: str = TAILBRIDGE_PINNED_SHA256
    # None (or equal to the primary) disables the fallback.
    fallback_commit: str | None = TAILBRIDGE_FALLBACK_PINNED_REF
    fallback_sha256: str | None = TAILBRIDGE_FALLBACK_PINNED_SHA256
    control_relay: str | None = CONTROL_RELAY_DEFAULT
    tailscale_cli: str | None = None
    ssh: str | None = None
    derp_ws_stock: bool = True
    key_expiry_s: int = KEY_EXPIRY_S

    def __post_init__(self) -> None:
        if not re.fullmatch(r"tag:[a-zA-Z][a-zA-Z0-9-]*", self.tag):
            raise ValidationError("The tailnet tag must look like tag:name.")
        if len(self.tailbridge_commit) != 40 or not all(c in "0123456789abcdef" for c in self.tailbridge_commit):
            raise ValidationError("DOT_BRIDGE_TAILBRIDGE_COMMIT must be a full 40-hex commit.")
        if len(self.tailbridge_sha256) != 64 or not all(c in "0123456789abcdef" for c in self.tailbridge_sha256):
            raise ValidationError("DOT_BRIDGE_TAILBRIDGE_SHA256 must be 64 lowercase hex characters.")
        if bool(self.fallback_commit) != bool(self.fallback_sha256) or (
            self.fallback_commit
            and (
                len(self.fallback_commit) != 40
                or len(self.fallback_sha256 or "") != 64
                or not all(c in "0123456789abcdef" for c in self.fallback_commit + (self.fallback_sha256 or ""))
            )
        ):
            raise ValidationError("The tailbridge fallback pin needs a 40-hex commit and a 64-hex sha256.")
        if self.control_relay and not self.control_relay.startswith("https://"):
            raise ValidationError("The control relay must be an https:// URL.")
        if not 60 <= int(self.key_expiry_s) <= 600:
            raise ValidationError("The key expiry must be 60..600 seconds.")

    @staticmethod
    def credential_path(oauth_file=None, environ=None) -> Path | None:
        env = bridge_env if environ is None else environ
        source = oauth_file or env.get("DOT_BRIDGE_TS_CREDENTIAL_FILE") or env.get("DOT_BRIDGE_TS_OAUTH_FILE")
        return Path(source).expanduser() if source else None

    @classmethod
    def from_env(cls, oauth_file: str | Path | None = None, environ: dict[str, str] | None = None) -> TailnetConfig:
        env = bridge_env if environ is None else environ
        commit, digest = env.get("DOT_BRIDGE_TAILBRIDGE_COMMIT"), env.get("DOT_BRIDGE_TAILBRIDGE_SHA256")
        if bool(commit) != bool(digest):
            raise ValidationError("Set DOT_BRIDGE_TAILBRIDGE_COMMIT and DOT_BRIDGE_TAILBRIDGE_SHA256 together.")
        relay = env.get("DOT_BRIDGE_TS_CONTROL_RELAY")
        if relay is None and environ is None:
            path = Path.home() / ".config" / "dot_bridge" / "control-relay"
            try:
                relay = path.read_text(encoding="utf-8-sig")
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise ValidationError("Cannot read the configured tailnet control relay.") from exc
        relay = (relay or "").strip()
        return cls(
            oauth_file=cls.credential_path(oauth_file, environ),
            tag=env.get("DOT_BRIDGE_TS_TAG") or TAG_DEFAULT,
            tailbridge_commit=(commit or TAILBRIDGE_PINNED_REF).lower(),
            tailbridge_sha256=(digest or TAILBRIDGE_PINNED_SHA256).lower(),
            control_relay=None if relay.lower() in ("", "off", "none") else relay,
            tailscale_cli=env.get("DOT_BRIDGE_TAILSCALE_CLI") or None,
            ssh=env.get("DOT_BRIDGE_SSH") or None,
            derp_ws_stock=env.get("DOT_BRIDGE_TS_DERP_WS_STOCK", "1").strip().lower() not in ("0", "false", "off"),
        )

    @property
    def tailbridge_url(self) -> str:
        return TAILBRIDGE_URL.format(commit=self.tailbridge_commit)

    @property
    def fallback(self) -> tuple[str, str, str] | None:
        """(commit, url, sha256) of the fallback pin, or None when there is none."""
        if not self.fallback_commit or not self.fallback_sha256 or self.fallback_commit == self.tailbridge_commit:
            return None
        return self.fallback_commit, TAILBRIDGE_URL.format(commit=self.fallback_commit), self.fallback_sha256

    def credentials(self) -> tuple[str | None, str]:
        """Return the OAuth pair or (None, API token). Never guess between mixed credentials."""
        if self.oauth_file is None:
            raise TailnetCredentialError(
                "oauth_file_not_configured",
                "No credential file. Set DOT_BRIDGE_TS_CREDENTIAL_FILE. " + _SETUP,
            )
        try:
            text = self.oauth_file.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError:
            raise TailnetCredentialError(
                "oauth_file_not_utf8", "Unknown credential. Save the file as UTF-8. " + _SETUP
            ) from None
        except (OSError, ValueError):
            raise TailnetCredentialError(
                "oauth_file_unreadable", "Unreadable credential file. Check the path and permissions. " + _SETUP
            ) from None
        pairs = {}
        invalid = False
        for line in map(str.strip, text.splitlines()):
            if not line or line.startswith("#"):
                continue
            name, _, value = line.partition("=")
            name, value = name.strip(), value.strip()
            if line.startswith("tskey-"):
                name, value = "api_key", line
                invalid |= not line.startswith("tskey-api-")
            if value.startswith("tskey-auth-"):
                raise TailnetAuthKey()
            if name in ("api_key", "client_id", "client_secret"):
                invalid |= name in pairs or not value or any(c.isspace() for c in value)
                pairs[name] = value
        if (
            not invalid
            and pairs.keys() == {"client_id", "client_secret"}
            and not any(v.startswith("tskey-api-") for v in pairs.values())
        ):
            return pairs["client_id"], pairs["client_secret"]
        if not invalid and pairs.keys() == {"api_key"}:
            token = pairs["api_key"]
            if (
                token.isascii()
                and token.isprintable()
                and not token.startswith("tskey-client-")
                and token != "tskey-api-"
            ):
                return None, token
        raise TailnetCredentialError(
            "oauth_file_invalid",
            "Unknown or mixed credentials. Save one API access token alone or on an api_key= line. "
            "For OAuth, include both client_id= and client_secret= lines. " + _SETUP,
        )

    def credential_kind(self) -> str:
        try:
            client_id, _ = self.credentials()
        except TailnetAuthKey:
            return "auth_key"
        except TailnetUnavailable as exc:
            return {"oauth_file_not_configured": "none", "oauth_file_unreadable": "unreadable"}.get(
                exc.reason, "unknown"
            )
        return "oauth" if client_id is not None else "api_key"

    def public(self) -> dict[str, Any]:
        return {
            "oauth_file_configured": self.oauth_file is not None,
            "credential_kind": self.credential_kind(),
            "tag": self.tag,
            "tailbridge": {
                "commit": self.tailbridge_commit[:12],
                "sha256": self.tailbridge_sha256[:12],
                "fallback": self.fallback[0][:12] if self.fallback else None,
            },
            # Whether a relay is set, never its address: a relay host can name the operator or the tailnet.
            "control_relay_configured": bool(self.control_relay),
            "derp_ws_stock": self.derp_ws_stock,
            "key_expiry_s": self.key_expiry_s,
        }


# --- Tailscale API ---

Opener = Callable[..., Any]
_HUJSON = "application/hujson"
_ACL = "/tailnet/-/acl"


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate policy key")
    return obj


# Mask comments and trailing commas only in a parsing copy. Keep string literals intact
# and retain every offset so the edit can be a single insertion into the original.
_LEXEME = re.compile(r'"(?:[^"\\]|\\.)*"|//[^\r\n]*|/\*.*?\*/|\S', re.S)


def _tag_change(source: str, tag: str) -> tuple[int, str] | None:
    clean = list(source)
    depth = 0
    previous = ""
    comma = owners_at = root = None
    for match in _LEXEME.finditer(source):
        token = match[0]
        if token.startswith(("//", "/*")):
            clean[match.start() : match.end()] = " " * len(token)
            continue
        if token in ("}", "]"):
            depth -= 1
            if comma is not None:
                clean[comma] = " "
        elif token in ("{", "["):
            if depth == 0:
                root = match.end()
            elif depth == 1 and token == "{" and previous == "tagOwners":
                owners_at = match.end()
            depth += 1
        elif depth == 1 and token.startswith('"'):
            previous = json.loads(token)
        comma = match.start() if token == "," else None
    policy = json.loads("".join(clean), object_pairs_hook=_unique_object)
    if not isinstance(policy, dict) or root is None:
        raise ValueError("Expected policy object")
    owners = policy.get("tagOwners", {})
    if not isinstance(owners, dict) or ("tagOwners" in policy and owners_at is None):
        raise ValueError("Expected tagOwners object")
    if tag in owners:
        if not isinstance(owners[tag], list):
            raise ValueError("Expected owner list")
        return None
    line = f'"{tag}": []'
    if owners_at is None:
        line = '"tagOwners": {' + line + "}"
        pos, populated = root, bool(policy)
    else:
        pos, populated = owners_at, bool(owners)
    if populated:
        line += ","
    whitespace = re.match(r"[ \t]*(\r?\n[ \t]*)", source[pos:])
    if whitespace:
        line = whitespace[1] + line
    return pos, line


class TailscaleApi:
    """The few API calls the lifecycle needs. Errors carry method, route and status only: never a body,
    a key, a device id or the bearer token."""

    def __init__(
        self,
        client_id: str | None,
        client_secret: str,
        *,
        opener: Opener | None = None,
        base: str = API_BASE,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cid, self._secret = client_id, client_secret
        self.kind = "api_key" if client_id is None else "oauth"
        self._open = opener or urllib.request.urlopen
        self.base = base.rstrip("/")
        self.clock = clock
        self._bearer: str | None = None
        self._bearer_until = 0.0

    def _failure(self, reason: str, message: str, step: str = _SETUP, *, status=None) -> TailnetUnavailable:
        error = TailnetUnavailable(reason, message)
        error.status_code = status
        explain_error(error, self.kind, step)
        return error

    def _send(self, method: str, path: str, route: str, headers: dict[str, str], data: bytes | None, *, auth=True):
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        if auth:
            # Never forward the local credential across redirects.
            req.add_unredirected_header("Authorization", "Bearer " + self._token())
        try:
            with self._open(req, timeout=30) as res:
                status = int(getattr(res, "status", 200))
                fields = {k.lower(): v for k, v in getattr(res, "headers", {}).items()}
                body = res.read() if 200 <= status < 300 else b""
        except urllib.error.HTTPError as exc:
            status, fields, body = int(exc.code), {}, b""
            exc.close()
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise self._failure(
                "api_unreachable", f"Tailscale {method} {route} failed ({type(exc).__name__})."
            ) from None
        if status == 401 and self.kind == "api_key":
            raise self._failure(
                "api_unauthorized",
                "Tailscale rejected the token (HTTP 401). It may have expired. "
                "Open Settings, then Keys, then Generate access token. Replace the local token.",
                status=401,
            )
        return status, fields, body

    def _request(self, method: str, path: str, route: str, *, body: Any = None, form: bool = False, auth=True):
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = urllib.parse.urlencode(body).encode() if form else json.dumps(body).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded" if form else "application/json"
        status, _, raw = self._send(method, path, route, headers, data, auth=auth)
        try:
            return status, json.loads(raw or b"{}")
        except (ValueError, RecursionError):
            raise self._failure("api_response", f"Tailscale {method} {route} returned invalid JSON.") from None

    def _token(self) -> str:
        if self._cid is None:
            return self._secret
        if self._bearer and self.clock() < self._bearer_until:
            return self._bearer
        status, data = self._request(
            "POST",
            "/oauth/token",
            "/oauth/token",
            body={"client_id": self._cid, "client_secret": self._secret, "grant_type": "client_credentials"},
            form=True,
            auth=False,
        )
        token = data.get("access_token") if isinstance(data, dict) else None
        if status != 200 or not isinstance(token, str) or not token:
            raise self._failure(
                "oauth_rejected",
                f"Tailscale rejected the OAuth exchange (HTTP {status}). Check the client file.",
                status=status,
            )
        try:
            lifetime = float(data.get("expires_in") or 3600)
        except (ValueError, TypeError, OverflowError):
            raise self._failure("oauth_rejected", "Tailscale returned an invalid OAuth lifetime.") from None
        self._bearer = token
        self._bearer_until = self.clock() + max(60.0, lifetime - 120.0)
        return token

    def mint_key(
        self, tag: str, *, expiry_s: int, description: str, persistent: bool = False, enrollment_id: str | None = None
    ) -> tuple[str, str]:
        """Mint one tagged key. A persistent node still consumes the key on first use."""
        if type(persistent) is not bool or not re.fullmatch(r"tag:[a-zA-Z][a-zA-Z0-9-]*", tag):
            raise ValueError("Expected one device tag and a boolean persistence setting.")
        body = {
            "capabilities": {
                "devices": {
                    "create": {"reusable": False, "ephemeral": not persistent, "preauthorized": True, "tags": [tag]}
                }
            },
            "expirySeconds": int(expiry_s),
            "description": description,
        }
        self.last_mint_attributed = False
        if enrollment_id is not None:
            if not re.fullmatch(r"[0-9a-f]{32}", enrollment_id):
                raise ValueError("Invalid enrollment reference.")
            body["capabilities"]["devices"]["create"]["nodeAttributes"] = {"custom:computeEnrollment": enrollment_id}
        status, data = self._request("POST", "/tailnet/-/keys", "/tailnet/-/keys", body=body)
        if status == 403 and enrollment_id is not None:
            # Custom node attributes are a paid feature: Tailscale answers 403 "feature not available on current
            # billing plan" (MEASURED 2026-12-20, CMP-26) while the same key without them is issued. Retry once
            # without the attribute; callers then bind the device by its fresh hostname instead.
            del body["capabilities"]["devices"]["create"]["nodeAttributes"]
            status, data = self._request("POST", "/tailnet/-/keys", "/tailnet/-/keys", body=body)
        else:
            self.last_mint_attributed = enrollment_id is not None
        key, kid = (data.get("key"), data.get("id")) if isinstance(data, dict) else (None, None)
        if (
            status != 200
            or not isinstance(key, str)
            or not key.startswith("tskey-auth-")
            or not key.isascii()
            or not key.isprintable()
            or (self._cid is None and self._secret in key)
        ):
            error = TailnetJoinFailed(
                "mint",
                f"Tailscale did not issue an auth key (HTTP {status}). Check tag ownership and auth_keys write access.",
            )
            error.status_code = status
            explain_error(error, self.kind, _SETUP)
            raise error
        return str(kid or ""), key

    def revoke_key(self, key_id: str) -> int:
        if not key_id:
            return 0
        return self._request("DELETE", "/tailnet/-/keys/" + urllib.parse.quote(key_id), "/tailnet/-/keys/{id}")[0]

    def delete_device(self, node_id: str) -> int:
        return self._request("DELETE", "/device/" + urllib.parse.quote(node_id), "/device/{id}")[0]

    def enrollment_id(self, node_id: str) -> str | None:
        status, data = self._request(
            "GET", "/device/" + urllib.parse.quote(node_id, safe="") + "/attributes", "/device/{id}/attributes"
        )
        if status != 200 or not isinstance(data, dict) or not isinstance(data.get("attributes"), dict):
            raise self._failure("api_verify", "Cannot verify guest enrollment attributes.", status=status)
        return data["attributes"].get("custom:computeEnrollment")

    def device_status(self, node_id: str) -> int:
        return self._request("GET", "/device/" + urllib.parse.quote(node_id), "/device/{id}")[0]

    def list_devices(self) -> list[dict[str, Any]]:
        status, data = self._request("GET", "/tailnet/-/devices?fields=all", "/tailnet/-/devices")
        if status != 200:
            raise self._failure(
                "api_devices",
                f"Tailscale device listing returned HTTP {status}. Check devices:core access.",
                status=status,
            )
        rows = data.get("devices") if isinstance(data, dict) else None
        if (
            not isinstance(rows, list)
            or any(data.get(k) for k in ("error", "hasMore", "has_more", "nextCursor", "next_cursor", "next"))
            or any(
                not isinstance(d, dict) or not isinstance(d.get("tags", []), list) or not _device_id(d) for d in rows
            )
        ):
            raise self._failure("api_devices", "Tailscale returned an invalid device list.")
        return rows

    def tagged_devices(self, tag: str) -> list[dict[str, Any]]:
        return [d for d in self.list_devices() if tag in (d.get("tags") or [])]

    def setup(self, tag: str, *, yes: bool = False) -> dict[str, Any]:
        """Check policy access and tag definition without minting any keys."""
        status, fields, raw = self._send("GET", _ACL, _ACL, {"Accept": _HUJSON}, None)
        if status != 200:
            raise self._failure(
                "policy_read",
                f"Policy read returned HTTP {status}. Check policy_file read access or use an admin API token.",
            )
        try:
            source = raw.decode("utf-8")
            edit = _tag_change(source, tag)
        except (ValueError, RecursionError):
            raise self._failure(
                "policy_invalid", f'Cannot parse the policy safely. Check "{tag}": [] under tagOwners.'
            ) from None
        report = {
            "credential_kind": self.kind,
            "tag": tag,
            "ready": edit is None,
            "applied": False,
            "scope": "tag_policy",
            "registration": "unverified",
        }
        if edit is None:
            return report
        pos, addition = edit
        change = addition.strip()
        target = "the policy root" if change.startswith('"tagOwners"') else "tagOwners"
        manual = f"Add this line first in {target}. {change} " + _SETUP
        if fields.get("content-type", "").partition(";")[0].strip().lower() != _HUJSON:
            raise self._failure(
                "policy_format", "Tailscale did not return HuJSON. A rewrite could lose comments.", manual
            )
        etag = fields.get("etag", "").strip()
        if not re.fullmatch(r'"[!#-~]+"', etag):
            raise self._failure(
                "policy_etag", "Tailscale returned no strong ETag. The bridge cannot detect concurrent edits.", manual
            )
        candidate = (source[:pos] + addition + source[pos:]).encode()
        headers = {"Content-Type": _HUJSON, "Accept": "application/json"}
        validate = _ACL + "/validate"
        status, _, body = self._send("POST", validate, validate, headers, candidate)
        try:
            result = json.loads(body or b"{}")
        except (ValueError, RecursionError):
            result = None
        if (
            status not in (200, 204)
            or not isinstance(result, dict)
            or result.get("valid", True) is not True
            or any(result.get(k) for k in ("errors", "error", "message"))
        ):
            raise self._failure(
                "policy_validation",
                f"Tailscale did not confirm policy validation (HTTP {status}). Check policy_file access.",
                manual,
            )
        report.update(change=change, validated=True)
        if not yes:
            return {**report, "next_call": "dot_bridge tailnet setup --tailscale-credential-file FILE --yes"}
        status, _, _ = self._send("POST", _ACL, _ACL, {**headers, "If-Match": etag}, candidate)
        if status in (409, 412):
            raise self._failure(
                "policy_changed", f"The policy changed during setup (HTTP {status}). Review a fresh preview."
            )
        if status not in (200, 204):
            raise self._failure(
                "policy_write",
                f"Tailscale refused the policy update (HTTP {status}). Check policy_file write access.",
                manual,
            )
        return {**report, "ready": True, "applied": True}


# --- this PC's Tailscale client ---


class PcTailscale:
    """Admin-side checks through this PC's own Tailscale CLI. Read-only: it never changes settings."""

    def __init__(self, cli: str | None = None, *, runner: Callable[..., Any] = subprocess.run) -> None:
        self.cli = cli or shutil.which("tailscale") or (WINDOWS_CLI if Path(WINDOWS_CLI).exists() else None)
        self.run = runner

    def status(self) -> dict[str, Any]:
        if not self.cli:
            raise TailnetUnavailable("pc_tailscale_missing", "Tailnet unavailable: no Tailscale CLI on this PC.")
        try:
            # UTF-8 explicitly: the Windows ANSI code page cannot decode non-ASCII peer names.
            res = self.run(
                [self.cli, "status", "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                **BACKGROUND,
            )
            data = json.loads(res.stdout or "{}")
        except (OSError, ValueError, subprocess.TimeoutExpired):
            raise TailnetUnavailable("pc_tailscale_unreadable") from None
        if not isinstance(data, dict) or data.get("BackendState") != "Running":
            raise TailnetUnavailable("pc_tailscale_not_running")
        return data

    def peer(self, node_sha: str) -> dict[str, Any] | None:
        for peer in (self.status().get("Peer") or {}).values():
            if isinstance(peer, dict) and isinstance(peer.get("ID"), str) and sha(peer["ID"]) == node_sha:
                return peer
        return None

    def ping(self, addr: str) -> bool:
        try:
            res = self.run(
                [self.cli, "ping", "--until-direct=false", "-c", "5", "--timeout", "10s", addr],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
                **BACKGROUND,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return "pong from" in (res.stdout or "")

    def path(self, node_sha: str) -> str | None:
        """How packets of this PC reach a node, measured by Tailscale's own ping: direct, relayed (DERP or a peer
        relay), or None without an answer. The ping ends with the first direct answer."""
        peer = self.peer(node_sha)
        if not (addr := peer_addr(peer) if peer else None):
            return None
        options = dict(capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=40)
        try:
            text = (
                self.run([self.cli, "ping", "-c", "5", "--timeout", "3s", addr], **options, **BACKGROUND).stdout or ""
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        ways = re.findall(r"pong from .* via (\S+) in ", text)
        return ("relayed" if ways[-1].startswith(("DERP(", "peer-relay(")) else "direct") if ways else None


def peer_addr(peer: dict[str, Any]) -> str | None:
    for ip in peer.get("TailscaleIPs") or []:
        if isinstance(ip, str) and "." in ip:
            return ip
    return None


# --- container scripts (parameters travel as argv, never interpolated) ---

ID_HELPER = r"""# dot_bridge: report this process' real supplementary groups to Tailscale SSH (rootless incubator).
if [ "${1:-}" = -Gz ] && [ "$#" -le 2 ]; then
    case ${2-$DTN_USER} in
        "$DTN_USER"|"$DTN_UID")
            sed -n 's/^Groups:[[:space:]]*//p' /proc/self/status | tr -s ' \t' '\n\n' | sed '/^$/d' | tr '\n' '\000'
            exit 0;;
    esac
fi
[ -z "${DTN_ID_HELPER:-}" ] || exit 2
DTN_ID_HELPER=1; export DTN_ID_HELPER
d=$(CDPATH='' cd -P "$(dirname "$0")" && pwd) || exit 2
PATH=${PATH#"$d:"}
exec id "$@"
"""

INSTALL_SCRIPT = r"""set -u
url=$1; digest=$2; host=$3; tag=$4; relay=$5; stock=$6; furl=${7:-}; fdigest=${8:-}
p=$HOME/.dtn; k=$HOME/.dtn-k; tb=$HOME/.dtn-tailbridge
managed_files=${9:-worker}
umask 077
echo "HOME_DIR=$HOME"
for c in curl sha256sum setsid sed tr mktemp; do
    command -v "$c" >/dev/null 2>&1 || { echo "REASON=missing_$c"; exit 3; }
done
[ -r /proc/self/status ] || { echo REASON=no_proc; exit 3; }
code=$(curl -sS -m 25 -o /dev/null -w '%{http_code}' 'https://controlplane.tailscale.com/key?v=130' 2>/dev/null)
[ "$code" = 200 ] || { echo "REASON=control_unreachable_$code"; exit 3; }
mkdir -p "$k" && chmod 700 "$k" || { echo REASON=key_dir; exit 3; }
has() { [ -f "$tb" ] && echo "$1  $tb" | sha256sum -c >/dev/null 2>&1; }
fetch() {  # url digest: download and verify under a private name, or fail with the step that failed
    part=$(mktemp "$tb.part.XXXXXXXX") || { echo download; return 1; }
    curl -fsSL --max-time 120 -o "$part" "$1" || { rm -f "$part"; echo download; return 1; }
    echo "$2  $part" | sha256sum -c >/dev/null 2>&1 || { rm -f "$part"; echo checksum; return 1; }
    mv -f "$part" "$tb"
}
pin=primary
if ! has "$digest"; then
    if ! step=$(fetch "$url" "$digest"); then
        [ -n "$furl" ] || { echo "STEP=$step"; exit 4; }
        echo "PRIMARY_FAILED=$step"
        pin=fallback
        if ! has "$fdigest"; then
            step=$(fetch "$furl" "$fdigest") || { echo "STEP=$step"; exit 4; }
        fi
    fi
fi
echo "PIN=$pin"
native_stock=0; grep -q -- '--derp-ws-stock' "$tb" && native_stock=1
native_ids=0; grep -q 'TAILBRIDGE_ID_HELPER' "$tb" && native_ids=1
set -- cloud install --ephemeral --persistence none --no-login --prefix "$p" --hostname "$host" --tags "$tag"
[ -z "$relay" ] || set -- "$@" --control-relay "$relay"
[ "$stock" = 1 ] && [ "$native_stock" = 1 ] && set -- "$@" --derp-ws-stock
# A new session: the platform ends the session of each command after it returns.
setsid -w sh "$tb" "$@" > "$k/install.log" 2>&1 || {
    echo STEP=install; tail -n 2 "$k/install.log" | cut -c1-160 | sed 's/^/LOG=/'; exit 5; }
if [ "$managed_files" != compute ]; then
changed=0
knob='export TS_DEBUG_DERP_WS_CLIENT=true'
if [ "$stock" = 1 ] && [ "$native_stock" = 0 ] && ! grep -qx "$knob" "$p/environment.sh"; then
    echo "$knob" >> "$p/environment.sh"; changed=1
fi
if [ "$native_ids" = 0 ]; then
    mkdir -p "$p/ssh-user-bin"
    { printf "#!/bin/sh\nDTN_USER='%s'\nDTN_UID='%s'\n" "$(id -un)" "$(id -u)"; cat "$k/id-helper"; } \
        > "$p/ssh-user-bin/id"
    chmod 700 "$p/ssh-user-bin/id"; changed=1
fi
rm -f "$k/id-helper"
if [ "$changed" = 1 ]; then
    setsid -w sh "$tb" cloud stop --prefix "$p" >/dev/null 2>&1
    setsid -w sh "$tb" cloud start --prefix "$p" >/dev/null 2>&1 || { echo STEP=start; exit 6; }
fi
fi
echo "STATE=$(sh "$tb" cloud status --prefix "$p" 2>/dev/null | sed -n 's/^backend=//p')"
echo "NATIVE=stock:$native_stock,ids:$native_ids"
"""

JOIN_SCRIPT = r"""set -u
host=$1; tag=$2
p=$HOME/.dtn; k=$HOME/.dtn-k/key
# If this command is cut short, the key file still goes.
setsid sh -c 'sleep 200; rm -f "$1"' _ "$k" >/dev/null 2>&1 < /dev/null &
chmod 600 "$k" 2>/dev/null
log="$p/logs/daemon.log"
offset=0
if [ -f "$log" ]; then offset=$(wc -c < "$log") || offset=-1; fi
"$p/bin/tailscale" up --auth-key="file:$k" --hostname="$host" --advertise-tags="$tag" --ssh \
    --accept-dns=false --accept-routes=false --timeout=120s > "$HOME/.dtn-k/up.log" 2>&1 &
up=$!
blocked=0
# A key lookup can succeed even when a proxy rejects registration. Count fresh records only.
while kill -0 "$up" 2>/dev/null; do
    sleep 1
    if [ "$offset" -ge 0 ] && [ -f "$log" ]; then
        count=$(tail -c "+$((offset+1))" "$log" 2>/dev/null |
            grep -Ec '(register request:|/machine/register).*HTTP (response: |status )?403([^0-9]|$)')
        if [ "$count" -ge 2 ]; then
            kill "$up" 2>/dev/null || :
            blocked=1
            break
        fi
    fi
done
wait "$up" 2>/dev/null
rc=$?
rm -f "$k"
if [ -e "$k" ]; then echo KEYFILE=present; else echo KEYFILE=removed; fi
echo "UP=$rc"
if [ "$blocked" = 1 ] && [ "$rc" != 0 ]; then
    echo CONTROL=register_403
    rm -f "$HOME/.dtn-k/up.log"
    exit 0
fi
[ "$rc" = 0 ] || tail -n 2 "$HOME/.dtn-k/up.log" | cut -c1-200 | sed 's/^/ERR=/'
rm -f "$HOME/.dtn-k/up.log"
echo STATUS_JSON
"$p/bin/tailscale" status --json --peers=false 2>/dev/null
"""

STATUS_SCRIPT = r"""p=$HOME/.dtn
[ -x "$p/bin/tailscale" ] || { echo NO_NODE; exit 0; }
echo STATUS_JSON
timeout 15 "$p/bin/tailscale" status --json --peers=false 2>/dev/null
"""

LEAVE_SCRIPT = r"""p=$HOME/.dtn; tb=$HOME/.dtn-tailbridge
if [ -x "$p/bin/tailscale" ]; then timeout 20 "$p/bin/tailscale" logout >/dev/null 2>&1; echo "LOGOUT=$?"; fi
if [ -f "$tb" ]; then setsid -w sh "$tb" cloud stop --prefix "$p" >/dev/null 2>&1; echo "STOP=$?"; fi
rm -rf "$HOME/.dtn-k"
echo DONE
"""


def _lines(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line and line.split("=", 1)[0].isupper():
            key, value = line.split("=", 1)
            out.setdefault(key, value)
    return out


def _status_json(text: str) -> dict[str, Any] | None:
    _, sep, rest = text.partition("STATUS_JSON")
    if not sep:
        return None
    try:
        data = json.loads(rest.strip() or "null")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _self_facts(status: dict[str, Any] | None) -> dict[str, Any]:
    me = (status or {}).get("Self") if isinstance((status or {}).get("Self"), dict) else {}
    return {
        "backend": (status or {}).get("BackendState"),
        "node_id": me.get("ID") if isinstance(me.get("ID"), str) else None,
        "tags": list(me.get("Tags") or []),
        "ephemeral": status.get("Ephemeral") if isinstance(status, dict) else None,
    }


def safe_view(t: dict[str, Any] | None) -> dict[str, Any] | None:
    """The registry's tailnet record with nothing that names the node."""
    if not isinstance(t, dict):
        return None
    out = {
        k: t.get(k)
        for k in (
            "status",
            "tag",
            "joined_at",
            "left_at",
            "error_code",
            "reason",
            "tailbridge",
            "tailbridge_pin",
            "primary_failed",
            "derp",
            "pc_online",
            "verified_gone",
            "pc_check",
        )
        if t.get(k) is not None
    }
    if t.get("node_sha"):
        out["node"] = str(t["node_sha"])[:12]
    return out


def _device_id(dev: dict[str, Any]) -> str | None:
    node_id = dev.get("nodeId") or dev.get("id")
    return node_id if isinstance(node_id, str) and node_id else None


def _owned(dev: dict[str, Any], node_sha: str | None, host_sha: str | None) -> bool:
    """A device is this record's node when its node id hashes to the recorded one and, when a hostname
    hash was recorded, its hostname does too. With no node id (a join whose response was lost) the
    hostname, a fresh random name per join, identifies it alone."""
    host = dev.get("hostname")
    host_ok = isinstance(host, str) and bool(host_sha) and sha(host) == host_sha
    if node_sha:
        node_id = _device_id(dev)
        return node_id is not None and sha(node_id) == node_sha and (not host_sha or host_ok)
    return host_ok


# --- lifecycle ---


def verified_environment_id(asb: Any, backend: Any, thread_id: str) -> str | None:
    """The worker's managed container, verified against the account's computers so a tailnet key is never
    written to, nor a join script run on, the PC relay or the Dot workspace. None while no environment exists."""
    from .env_access import managed_environment_id

    try:
        return managed_environment_id(asb, backend, thread_id)
    except BridgeError as exc:
        if exc.code in ("environment_unverified", "environment_unsupported"):
            raise TailnetUnavailable(exc.code, "Tailnet refused: " + str(exc)) from None
        raise


# Read only three variables, on each login. No proxy values enter the script,
# command line, bridge logs or profile files. Never interpret data as shell code.
PROXY_SHELL = r"""# dot_bridge guest proxy
_dot_bridge_proxy() {
    case $- in *x*) return 1 ;; esac
    _db_values=$(/usr/bin/python3 -IB - 2>/dev/null <<'PY_PROXY'
import ssl
from pathlib import Path

names = (b"HTTP_PROXY", b"HTTPS_PROXY", b"CODEX_PROXY_CERT")
values = {}
for entry in Path("/proc/1/environ").read_bytes().split(b"\0"):
    key, _, value = entry.partition(b"=")
    if key in names:
        if key in values or not value or any(c < 32 for c in value):
            raise SystemExit(1)
        values[key] = value.decode()
bundle = Path(values[names[2]])
if not bundle.is_absolute() or not bundle.is_file():
    raise SystemExit(1)
trust = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
trust.load_verify_locations(cafile=str(bundle))
if not trust.get_ca_certs():
    raise SystemExit(1)
print(*(values[name] for name in names), sep="\n")
PY_PROXY
    ) || return 1
    {
        IFS= read -r HTTP_PROXY
        IFS= read -r HTTPS_PROXY
        IFS= read -r CODEX_PROXY_CERT
    } <<DB_VALUES
$_db_values
DB_VALUES
    unset _db_values
    export HTTP_PROXY HTTPS_PROXY CODEX_PROXY_CERT UV_SYSTEM_CERTS=1
    export SSL_CERT_FILE="$CODEX_PROXY_CERT" REQUESTS_CA_BUNDLE="$CODEX_PROXY_CERT"
    export NODE_EXTRA_CA_CERTS="$CODEX_PROXY_CERT" PIP_CERT="$CODEX_PROXY_CERT"
}
_dot_bridge_proxy
"""

PROXY_INSTALL = r"""set -eu
umask 077
/usr/bin/python3 -IB - <<'PY'
import os
import tempfile
from pathlib import Path

home = Path.home()
def publish(path, data, mode=0o600):
    with tempfile.NamedTemporaryFile(dir=home, delete=False) as tmp:
        tmp.write(data)
    os.chmod(tmp.name, mode)
    os.replace(tmp.name, path)

publish(home / ".dot-bridge-proxy.sh", __PAYLOAD__)
hook = b'. "$HOME/.dot-bridge-proxy.sh" || :\n'
for name in (".bashrc", ".profile"):
    path = home / name
    if path.is_symlink():
        raise SystemExit(1)
    old = path.read_bytes() if path.exists() else b""
    updated = hook + b"".join(line for line in old.splitlines(True) if line != hook)
    if old != updated:
        publish(path, updated, path.stat().st_mode & 0o7777 if path.exists() else 0o600)
PY
# shellcheck source=/dev/null
. "$HOME/.dot-bridge-proxy.sh"
""".replace("__PAYLOAD__", repr(PROXY_SHELL.encode()))


def install_proxy(service, env_id):
    result = service.execute(env_id, ["sh", "-c", PROXY_INSTALL], cwd="/tmp", timeout_ms=30000)
    if result.get("exit_code") != 0:
        raise TailnetJoinFailed("proxy", "Guest proxy or trusted CA unavailable.")


class TailnetWorkers:
    """One profile's tailnet lifecycle. `api_factory` and `pc` are seams for offline tests."""

    def __init__(
        self,
        home: Path,
        asb: Any,
        config: TailnetConfig,
        *,
        api_factory: Callable[[TailnetConfig], TailscaleApi] | None = None,
        pc: PcTailscale | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        backend: Any = None,
    ) -> None:
        self.home = home
        self.asb = asb
        self.backend = backend
        self.config = config
        self.env = EnvService(asb)
        self.registry = WorkerRegistry(home / ".dot_bridge" / "workers")
        self._api_factory = api_factory
        self._api: TailscaleApi | None = None
        self._api_kind: str | None = None
        self.pc = pc or PcTailscale(config.tailscale_cli)
        self.sleep = sleep
        self.clock = clock

    def require_api(self) -> TailscaleApi:
        """Read one credential snapshot per operation, before the first worker side effect."""
        if self._api is None:
            client_id, secret = self.config.credentials()
            self._api_kind = "api_key" if client_id is None else "oauth"
            self._api = self._api_factory(self.config) if self._api_factory else TailscaleApi(client_id, secret)
        return self._api

    api = property(require_api)

    # registry

    def _row(self, khash: str) -> dict[str, Any] | None:
        with self.registry.lock:
            return self.registry.load().get(khash)

    def _set(self, khash: str, **fields: Any) -> dict[str, Any] | None:
        def apply(row: dict[str, Any] | None) -> dict[str, Any] | None:
            if row is None:
                return None
            current = dict(row.get("tailnet") or {})
            current.update({k: v for k, v in fields.items()})
            row["tailnet"] = {k: v for k, v in current.items() if v is not None}
            return row

        row = self.registry.update(khash, apply)
        return (row or {}).get("tailnet")

    def _worker_lock(self, khash: str) -> FileLock:
        """Serializes join and leave of one worker, across threads and processes."""
        root = self.home / ".dot_bridge" / "tailnet" / "locks"
        _ensure_private_dir(root)
        return FileLock(str(root / (sha(khash, 32) + ".lock")))

    def _exec(self, env_id: str, script: str, *args: str, timeout_ms: int = 120_000) -> tuple[int, str]:
        res = self.env.execute(env_id, ["sh", "-c", script, "dtn", *args], cwd="/tmp", timeout_ms=timeout_ms)
        if res["exit_code"] is None:
            raise BridgeError("The container reported no exit code.", code="exit_code_missing")
        return int(res["exit_code"]), str(res["stdout"])

    def _audit(self, verb: str, env_id: str, t0: float, ok: bool, code: str | None = None) -> None:
        from .env_access import AuditLog

        row: dict[str, Any] = {
            "verb": verb,
            "target_kind": "worker",
            "target": sha(env_id, 12),
            "ok": ok,
            "duration_ms": int((self.clock() - t0) * 1000),
        }
        if code:
            row["error_code"] = code
        try:
            AuditLog(self.home).record(row)
        except (OSError, BridgeError):
            pass

    @_worker_errors
    def env_for(self, khash: str) -> str:
        row = self._row(khash)
        if row is None:
            raise BridgeError("Unknown worker.", code="unknown_id")
        if (row.get("environment") or {}).get("mode") != "managed":
            raise TailnetUnavailable("not_managed", "Tailnet needs a managed-container worker (environment=managed).")
        if row.get("status") not in ACTIVE_STATES or not isinstance(row.get("thread_id"), str):
            raise TailnetUnavailable("worker_closed", "That worker is closed; its container stopped with it.")
        env_id = verified_environment_id(self.asb, self.backend, row["thread_id"])
        if env_id is None:
            raise TailnetUnavailable("container_not_ready", "The container starts on the worker's first turn.")
        return env_id

    def _env_or_none(self, khash: str) -> str | None:
        try:
            return self.env_for(khash)
        except (BridgeError, OSError):
            return None

    # join

    @_worker_errors
    def join(self, khash: str, env_id: str | None = None) -> dict[str, Any]:
        """Install, mint, inject, join and check. Idempotent for a healthy node."""
        self.require_api()
        lock = self._worker_lock(khash)
        try:
            lock.acquire(timeout=JOIN_LOCK_WAIT_S)
        except Timeout:
            raise TailnetUnavailable("busy", "Another tailnet join or leave for this worker is running.") from None
        try:
            try:
                view = self._join_locked(khash, env_id)
            finally:
                left = self._honour_leave_request(khash, env_id)
            return left if left is not None else view
        finally:
            lock.release()

    def _honour_leave_request(self, khash: str, env_id: str | None) -> dict[str, Any] | None:
        """A leave that arrived while a join held the worker is carried out before the lock is released,
        so the row never claims a node that is being torn down. Returns the resulting view."""
        if not ((self._row(khash) or {}).get("tailnet") or {}).get("leave_requested"):
            return None
        try:
            res = self._leave_locked(khash, env_id or self._env_or_none(khash), strict=False)
        except (BridgeError, OSError):
            return None
        return res.get("tailnet") or {}

    def _join_locked(self, khash: str, env_id: str | None) -> dict[str, Any]:
        env_id = env_id or self.env_for(khash)
        install_proxy(self.env, env_id)
        current = (self._row(khash) or {}).get("tailnet") or {}
        if current.get("status") == "joined" and current.get("node_sha"):
            facts = self.remote_facts(env_id, attempts=STATUS_ATTEMPTS)
            if not facts["known"]:
                # A failed status read says nothing about the node: it is never deleted on that basis.
                raise TailnetUnavailable(
                    "node_status_unknown",
                    "Tailnet join skipped: the node's status could not be read, so the existing node was left "
                    "alone. Retry, or run `dot_bridge tailnet leave` first.",
                )
            if (
                facts.get("backend") == "Running"
                and facts.get("node_id")
                and sha(facts["node_id"]) == current["node_sha"]
            ):
                return safe_view(current) or {}
            # The container reports the recorded node stopped, logged out or gone: remove it before a new join.
            self._delete_node(current)
        t0 = self.clock()
        host = "dot-" + secrets.token_hex(4)
        # The hostname hash is recorded before anything is minted, so a join whose response is lost can
        # still be found and removed by leave or the reaper.
        self._set(
            khash,
            status="joining",
            error_code=None,
            reason=None,
            tag=self.config.tag,
            left_at=None,
            node_sha=None,
            host_sha=sha(host),
            verified_gone=None,
            pc_check=None,
            pc_online=None,
        )
        try:
            view = self._join(khash, env_id, host)
        except BridgeError as exc:
            reason = getattr(exc, "reason", None) or getattr(exc, "step", None)
            self._set(khash, status="failed", error_code=exc.code, reason=reason)
            self._audit("tailnet_join", env_id, t0, False, exc.code)
            raise
        self._audit("tailnet_join", env_id, t0, True)
        return view

    def _join(self, khash: str, env_id: str, host: str) -> dict[str, Any]:
        cfg = self.config
        self.env.write_file(env_id, "/tmp/.dtn-id-helper", ID_HELPER.encode())
        code, out = self._exec(
            env_id,
            'mkdir -p "$HOME/.dtn-k" && chmod 700 "$HOME/.dtn-k" && mv -f /tmp/.dtn-id-helper "$HOME/.dtn-k/id-helper"',
        )
        if code != 0:
            raise TailnetJoinFailed("stage")
        fallback = cfg.fallback
        code, out = self._exec(
            env_id,
            INSTALL_SCRIPT,
            cfg.tailbridge_url,
            cfg.tailbridge_sha256,
            host,
            cfg.tag,
            cfg.control_relay or "",
            "1" if cfg.derp_ws_stock else "0",
            *((fallback[1], fallback[2]) if fallback else ()),
            timeout_ms=INSTALL_TIMEOUT_MS,
        )
        facts = _lines(out)
        pin = "fallback" if facts.get("PIN") == "fallback" and fallback else "primary"
        used_commit = fallback[0] if pin == "fallback" and fallback else cfg.tailbridge_commit
        if code == 3:
            raise TailnetUnavailable(facts.get("REASON", "environment"))
        if code != 0 or "HOME_DIR" not in facts:
            raise TailnetJoinFailed(facts.get("STEP", "install"))
        home_dir = facts["HOME_DIR"]
        if not home_dir.startswith("/") or any(ord(c) < 32 for c in home_dir):
            raise TailnetJoinFailed("install", "The container reported an unusable home directory.")
        key_id, key = self.api.mint_key(cfg.tag, expiry_s=cfg.key_expiry_s, description="dot_bridge " + khash[:8])
        consumed = False
        node_id: str | None = None
        try:
            self.env.write_file(env_id, home_dir + "/.dtn-k/key", key.encode("ascii"))
            key = ""
            code, out = self._exec(env_id, JOIN_SCRIPT, host, cfg.tag, timeout_ms=JOIN_TIMEOUT_MS)
            lines = _lines(out)
            consumed = lines.get("UP") == "0"
            me = _self_facts(_status_json(out))
            node_id = me["node_id"]
            if lines.get("KEYFILE") != "removed":
                raise TailnetJoinFailed("key_cleanup", "The key file could not be confirmed removed.")
            if not consumed and lines.get("CONTROL") == "register_403":
                raise TailnetJoinFailed(
                    "control_plane_blocked",
                    "Tailscale registration returned HTTP 403 repeatedly. A proxy may block the control protocol. "
                    "Ask your operator for a trusted HTTPS control relay. "
                    "Set DOT_BRIDGE_TS_CONTROL_RELAY to its URL.",
                )
            if not consumed:
                raise TailnetJoinFailed("up", "tailscale up failed: " + redact_text(lines.get("ERR", "no detail")))
            if me["backend"] != "Running" or me["tags"] != [cfg.tag] or not node_id:
                raise TailnetJoinFailed("verify", "The node is not Running with exactly the expected tag.")
            # The node id comes from the container, which is not trusted: it is recorded only once the API
            # lists a tagged device with that id AND this join's fresh hostname.
            if not self._confirm_owned(node_id, host, cfg.tag):
                raise TailnetJoinFailed("verify", "The API does not list the node this join created.")
        except BaseException:
            key = ""
            if not consumed:
                try:
                    self.api.revoke_key(key_id)
                except BridgeError:
                    pass
            try:
                self._exec(env_id, LEAVE_SCRIPT, timeout_ms=60_000)
            except BridgeError:
                pass
            # Remove only what this join created: devices carrying its fresh hostname. A node id the
            # container reported is never used to choose a device to delete.
            try:
                self._delete_node({"host_sha": sha(host), "tag": cfg.tag})
            except BridgeError:
                pass
            raise
        node_sha = sha(node_id)
        online = self._wait_online(node_sha)
        derp = "websocket" if cfg.derp_ws_stock else "stock"
        t = self._set(
            khash,
            status="joined",
            node_sha=node_sha,
            host_sha=sha(host),
            tag=cfg.tag,
            joined_at=_now_iso(),
            tailbridge=used_commit[:12],
            tailbridge_pin=pin,
            **(
                {"primary_failed": facts["PRIMARY_FAILED"][:40]}
                if pin == "fallback" and facts.get("PRIMARY_FAILED")
                else {}
            ),
            derp=derp,
            pc_online=online,
            # The node joined, but this PC did not see it online or could not ping it: said, not hidden.
            reason=None if online else "pc_health_check_failed",
            verified_gone=None,
        )
        return safe_view(t) or {}

    def _confirm_owned(self, node_id: str, host: str, tag: str) -> bool:
        for attempt in range(OWNERSHIP_ATTEMPTS):
            for dev in self.api.tagged_devices(tag):
                if _device_id(dev) == node_id:
                    return dev.get("hostname") == host
            if attempt + 1 < OWNERSHIP_ATTEMPTS:
                self.sleep(STATUS_RETRY_S)
        return False

    def _wait_online(self, node_sha: str) -> bool:
        end = self.clock() + HEALTH_WAIT_S
        while True:
            try:
                peer = self.pc.peer(node_sha)
            except TailnetUnavailable:
                return False
            if peer and peer.get("Online"):
                addr = peer_addr(peer)
                return bool(addr) and self.pc.ping(addr)
            if self.clock() >= end:
                return False
            self.sleep(5.0)

    def remote_facts(self, env_id: str, *, attempts: int = 1) -> dict[str, Any]:
        """The container's own report of its node. `known` is False when the status could not be read
        (exec failure, no status JSON): unknown, never "stopped"."""
        for attempt in range(max(1, attempts)):
            try:
                _, out = self._exec(env_id, STATUS_SCRIPT, timeout_ms=60_000)
            except BridgeError:
                out = None
            if out is not None:
                if "NO_NODE" in out.split():
                    return {"backend": "NoNode", "node_id": None, "tags": [], "ephemeral": None, "known": True}
                status = _status_json(out)
                if status is not None and isinstance(status.get("BackendState"), str):
                    return {**_self_facts(status), "known": True}
            if attempt + 1 < attempts:
                self.sleep(STATUS_RETRY_S)
        return {"backend": None, "node_id": None, "tags": [], "ephemeral": None, "known": False}

    # leave

    def _can_manage_tag(self, tag: str) -> bool:
        # A full-role token must not expand its scope based on an older registry row.
        self.require_api()
        return tag == self.config.tag or self._api_kind == "oauth"

    def _remove_device(self, node_id: str) -> tuple[bool, bool]:
        """Return whether we deleted the device and whether the API confirms absence."""
        status = self.api.delete_device(node_id)
        if status not in (200, 204, 404):
            raise TailnetUnavailable(
                "api_delete", f"Tailscale refused device deletion (HTTP {status}). Check devices:core write access."
            )
        check = self.api.device_status(node_id)
        if check not in (200, 404):
            raise TailnetUnavailable(
                "api_verify", f"Tailscale could not verify removal (HTTP {check}). Check devices:core read access."
            )
        return status != 404, check == 404

    def _delete_node(self, record: dict[str, Any]) -> dict[str, Any]:
        """Delete the tagged devices that are this record's node (see `_owned`), under the tag stored on
        the record; verify a 404 and absence. `verified_gone` is None when nothing identifies the node."""
        node_sha, host_sha = record.get("node_sha"), record.get("host_sha")
        if not node_sha and not host_sha:
            return {"deleted": 0, "verified_gone": None}
        # A compute receipt binds the raw stable ID to its hash. Its hostname can change.
        device = record.get("device_ref")
        if isinstance(device, str) and device and sha(device) == node_sha:
            host_sha = None
        tag = record.get("tag") or self.config.tag
        if not self._can_manage_tag(tag):
            raise TailnetUnavailable(
                "tag_mismatch", "The recorded worker tag differs from DOT_BRIDGE_TS_TAG. Restore the original tag."
            )
        deleted, gone = 0, True
        for dev in self.api.tagged_devices(tag):
            if not _owned(dev, node_sha, host_sha):
                continue
            node_id = _device_id(dev)
            if node_id is None:
                gone = False
                continue
            removed, verified = self._remove_device(node_id)
            deleted += removed
            gone = gone and verified
        still = [d for d in self.api.tagged_devices(tag) if _owned(d, node_sha, host_sha)]
        return {"deleted": deleted, "verified_gone": gone and not still}

    def _pc_check(self, t: dict[str, Any]) -> str:
        """absent, present, or unavailable (this PC's Tailscale could not be read)."""
        node_sha, host_sha = t.get("node_sha"), t.get("host_sha")
        try:
            peers = (self.pc.status().get("Peer") or {}).values()
        except TailnetUnavailable:
            return "unavailable"
        for peer in peers:
            if not isinstance(peer, dict):
                continue
            pid, phost = peer.get("ID"), peer.get("HostName")
            if node_sha and isinstance(pid, str) and sha(pid) == node_sha:
                return "present"
            if host_sha and isinstance(phost, str) and sha(phost) == host_sha:
                return "present"
        return "absent"

    @_worker_errors
    def leave(self, khash: str, env_id: str | None = None, *, strict: bool = True) -> dict[str, Any]:
        """Logout and stop in the container (if reachable), then delete through the API and verify."""
        lock = self._worker_lock(khash)
        try:
            lock.acquire(timeout=LEAVE_LOCK_WAIT_S)
        except Timeout:
            # A join holds this worker. It carries out the leave when it finishes; until then nothing
            # is claimed as gone.
            view = self._set(khash, leave_requested=True)
            if strict:
                raise TailnetLeaveUnverified(
                    "This worker will leave after its current join finishes.",
                    details={"reason": "join_in_progress"},
                ) from None
            return {"tailnet": safe_view(view), "left": False, "verified_gone": False, "reason": "join_in_progress"}
        try:
            return self._leave_locked(khash, env_id, strict=strict)
        finally:
            lock.release()

    def _leave_locked(self, khash: str, env_id: str | None, *, strict: bool) -> dict[str, Any]:
        row = self._row(khash) or {}
        t = row.get("tailnet") or {}
        if t.get("status") not in ("joined", "joining", "failed", "leave_unverified"):
            if t.get("leave_requested"):
                self._set(khash, leave_requested=None)
            return {"tailnet": safe_view(t), "left": False, "verified_gone": True, "note": "not joined"}
        t0 = self.clock()
        in_container = False
        if env_id:
            try:
                code, out = self._exec(env_id, LEAVE_SCRIPT, timeout_ms=90_000)
                in_container = code == 0 and "DONE" in out
            except BridgeError:
                in_container = False
        verified, reason, pc_check = False, None, None
        failure = None
        try:
            api = self._delete_node(t)
            if api["verified_gone"] is None:
                reason = "node_unknown"  # nothing on the record identifies the node: never certified gone
            else:
                pc_check = self._pc_check(t)
                if pc_check == "present":
                    reason = "pc_still_lists_node"
                elif not api["verified_gone"]:
                    reason = "api_still_lists_node"
                elif pc_check == "unavailable" and strict:
                    reason = "pc_check_unavailable"
                else:
                    verified = True
        except TailnetUnavailable as exc:
            reason = exc.reason
            failure = exc
        status = "left" if verified else "leave_unverified"
        view = self._set(
            khash,
            status=status,
            left_at=_now_iso(),
            verified_gone=verified,
            reason=reason,
            pc_online=None,
            pc_check=pc_check,
            leave_requested=None,
        )
        if env_id:
            self._audit("tailnet_leave", env_id, t0, verified, None if verified else "tailnet_leave_unverified")
        if not verified and strict:
            if isinstance(failure, TailnetCredentialError):
                raise failure
            error = TailnetLeaveUnverified(
                str(failure) if failure else f"Cannot verify node removal ({reason or 'api'}).",
                details={"reason": reason or "api"},
            )
            if getattr(failure, "_tailnet_explained", False):
                error._tailnet_explained = True
            else:
                explain_error(error, self._api_kind or self.config, "Run dot_bridge tailnet reap --dry-run.")
            raise error
        return {"tailnet": safe_view(view), "left": in_container, "verified_gone": verified}

    # status

    def status(self, khash: str | None = None, *, live: bool = False) -> dict[str, Any]:
        with self.registry.lock:
            rows = self.registry.load()
        out = []
        for h, row in sorted(rows.items(), key=lambda kv: str(kv[1].get("created_at") or "")):
            if khash and h != khash:
                continue
            if not isinstance(row.get("tailnet"), dict):
                continue
            item: dict[str, Any] = {
                "key": h[:12],
                "worker_status": row.get("status"),
                **(safe_view(row["tailnet"]) or {}),
            }
            if live and row["tailnet"].get("status") == "joined" and row.get("status") in ACTIVE_STATES:
                item["live"] = self._live(h, row)
            out.append(item)
        return {"config": self.config.public(), "workers": out, "count": len(out)}

    def _live(self, khash: str, row: dict[str, Any]) -> dict[str, Any]:
        node_sha = row["tailnet"].get("node_sha")
        live: dict[str, Any] = {}
        try:
            facts = self.remote_facts(self.env_for(khash))
            live["node_backend"] = facts.get("backend")
            live["node_matches"] = bool(facts.get("node_id")) and sha(facts["node_id"]) == node_sha
        except BridgeError as exc:
            live["node_backend"] = None
            live["node_error"] = exc.code
        try:
            peer = self.pc.peer(node_sha) if node_sha else None
            live["pc_sees_node"] = peer is not None
            live["pc_online"] = bool(peer and peer.get("Online"))
            addr = peer_addr(peer) if peer else None
            live["ping"] = bool(addr) and self.pc.ping(addr)
        except TailnetUnavailable as exc:
            live["pc_error"] = exc.reason
        return live

    # reaper

    @_worker_errors
    def reap(self, *, dry_run: bool = False) -> dict[str, Any]:
        """Only a closed worker's recorded node and hostname can authorize removal."""
        from .container_lock import ContainerLock, compute_root

        with self.registry.lock:
            rows = self.registry.load()
        out = dict(tagged=0, held=0, recent_or_online=0, deleted=0, failed=0, unknown=0, dry_run=dry_run)
        tag = self.config.tag

        def classify(dev, records):
            node = _device_id(dev)
            host = dev.get("hostname")
            if not node:
                return "unknown"
            owners = []
            for key, row in records.items():
                receipt = row.get("tailnet")
                if not isinstance(receipt, dict):
                    continue
                if receipt.get("node_sha") != sha(node) and not (
                    host and isinstance(host, str) and receipt.get("host_sha") == sha(host)
                ):
                    continue
                if row.get("status") not in ("archived", "released"):
                    return "held"
                if (
                    receipt.get("tag") == tag
                    and receipt.get("node_sha")
                    and receipt.get("host_sha")
                    and receipt.get("status") in ("joined", "leave_unverified")
                    and _owned(dev, receipt["node_sha"], receipt["host_sha"])
                ):
                    owners.append(key)
            seen = _parse_iso(dev.get("lastSeen"))
            created = _parse_iso(dev.get("created"))
            if dev.get("connectedToControl") is True or any(
                t and self.clock() - t < REAP_GRACE_S for t in (seen, created)
            ):
                return "recent_or_online"
            if (
                dev.get("connectedToControl") is not False
                or not seen
                or not created
                or seen < created
                or len(owners) != 1
                or tag not in dev.get("tags", [])
            ):
                return "unknown"
            return (owners[0], node)

        for dev in self.api.tagged_devices(tag):
            out["tagged"] += 1
            candidate = classify(dev, rows)
            if isinstance(candidate, str):
                out[candidate] += 1
                continue
            key, node = candidate
            try:
                slot = ContainerLock.compute(compute_root(self.home, self.asb))
                with self._worker_lock(key).acquire(timeout=0), self.registry.lock, slot.mutex.acquire(timeout=0):
                    fresh = [d for d in self.api.tagged_devices(tag) if _device_id(d) == node]
                    current = self.registry.load()
                    if slot.holder() or ContainerLock(self.home).holder():
                        out["held"] += 1
                        continue
                    if (
                        len(fresh) != 1
                        or rows[key] != current.get(key)
                        or classify(fresh[0], current) != candidate
                        or fresh[0].get("created") != dev.get("created")
                        or self.registry.recovered
                    ):
                        out["unknown"] += 1
                        continue
                    if not dry_run:
                        _, gone = self._remove_device(node)
                        if not gone:
                            raise TailnetUnavailable(
                                "api_still_lists_node", "Removal remains unverified. Check the Tailscale console."
                            )
                    out["deleted"] += 1
            except (Timeout, OSError, BridgeError) as exc:
                if isinstance(exc, TailnetUnavailable):
                    explain_error(exc, self._api_kind or self.config, "Run dot_bridge tailnet reap --dry-run.")
                    out.setdefault("error", str(exc))
                out["failed"] += 1
        if out["unknown"] or out["failed"]:
            out.update(
                status="partial",
                suggested_action="Some devices remain unverified. Review them in the Tailscale console.",
            )
        # Rows whose node left the tailnet (closed workers, verified absent under the row's own tag) are
        # marked, but only if the row is still the one that was read: a concurrent re-join wins.
        if not dry_run:
            listings: dict[str, list[dict[str, Any]]] = {}
            for h, row in rows.items():
                t = row.get("tailnet") if isinstance(row.get("tailnet"), dict) else None
                if not t or t.get("status") != "leave_unverified" or not (t.get("node_sha") or t.get("host_sha")):
                    continue
                tag = t.get("tag") or self.config.tag
                if not self._can_manage_tag(tag):
                    continue
                if tag not in listings:
                    listings[tag] = self.api.tagged_devices(tag)
                if any(_owned(d, t.get("node_sha"), t.get("host_sha")) for d in listings[tag]):
                    continue
                self._mark_left_if_unchanged(h, t)
        return out

    def _mark_left_if_unchanged(self, khash: str, seen: dict[str, Any]) -> None:
        lock = self._worker_lock(khash)
        try:
            lock.acquire(timeout=0)
        except Timeout:
            return  # a join or leave is running for this worker; the next reap looks again
        try:

            def apply(row: dict[str, Any] | None) -> dict[str, Any] | None:
                t = (row or {}).get("tailnet") if isinstance((row or {}).get("tailnet"), dict) else None
                if (
                    row is None
                    or t is None
                    or t.get("status") != "leave_unverified"
                    or t.get("node_sha") != seen.get("node_sha")
                    or t.get("host_sha") != seen.get("host_sha")
                ):
                    return row
                row["tailnet"] = {
                    k: v
                    for k, v in {**t, "status": "left", "verified_gone": True, "reason": None}.items()
                    if v is not None
                }
                return row

            self.registry.update(khash, apply)
        finally:
            lock.release()

    # direct SSH (address resolved in memory, never printed)

    def ssh_argv(self, khash: str, extra: list[str], *, scp: bool = False) -> list[str]:
        t = (self._row(khash) or {}).get("tailnet") or {}
        if t.get("status") != "joined" or not t.get("node_sha"):
            raise TailnetUnavailable("not_joined", "That worker has no joined tailnet node.")
        peer = self.pc.peer(t["node_sha"])
        addr = peer_addr(peer) if peer else None
        if not addr:
            raise TailnetUnavailable("node_not_visible", "This PC does not see the worker's node.")
        tool = (
            (self.config.ssh and Path(self.config.ssh).with_name("scp" + Path(self.config.ssh).suffix)) if scp else None
        )
        binary = str(tool) if tool else (self.config.ssh or shutil.which("scp" if scp else "ssh"))
        if os.name == "nt" and not self.config.ssh:
            # MSYS ssh reinterprets quotes in Windows paths. Keep ssh and scp on the same native client.
            native = Path(bridge_env.get("SystemRoot", r"C:\Windows")) / "System32" / "OpenSSH"
            executable = native / ("scp.exe" if scp else "ssh.exe")
            if executable.is_file():
                binary = str(executable)
        if not binary:
            raise TailnetUnavailable("ssh_missing", "No OpenSSH client on this PC.")
        # Git/MSYS and Cygwin translate quoted Windows option paths a second time.
        client = (
            str(binary if Path(binary).is_absolute() else (shutil.which(binary) or binary)).replace("\\", "/").lower()
        )
        if any(part in client for part in ("/git/usr/", "/msys", "/cygwin")) or (
            os.name == "nt" and ("/usr/bin/" in client or (Path(client).parent / "msys-2.0.dll").is_file())
        ):
            raise ValidationError("Select native Windows OpenSSH for pinned host keys.")
        kh = self.home / ".dot_bridge" / "tailnet"
        _ensure_private_dir(kh)
        known_hosts = (kh / ("known_hosts_" + t["node_sha"])).as_posix()
        if '"' in known_hosts:
            raise ValidationError("The profile path contains a double quote; ssh cannot pin the host key there.")
        opts = [
            # Quoted: ssh splits an option value on whitespace, and expands % tokens.
            "-o",
            'UserKnownHostsFile="' + known_hosts.replace("%", "%%") + '"',
            "-o",
            "StrictHostKeyChecking=accept-new",
            # The address never lands in known_hosts (an alias, hashed) or in ssh's own notices.
            "-o",
            "HostKeyAlias=dot-worker-" + str(t["node_sha"])[:12],
            "-o",
            "HashKnownHosts=yes",
            "-o",
            "CheckHostIP=no",
            "-o",
            "LogLevel=ERROR",
        ]
        if scp:
            args = [("agent@" + addr + ":" + a[1:]) if a.startswith(":") else a for a in extra]
            if not any(a.startswith("agent@") for a in args):
                raise ValidationError("Name the remote side as :/path (for example :/workspace/file).")
            return [binary, *opts, *args]
        return [binary, *opts, "agent@" + addr, *extra]


def join_agent_worker(pool: Any, key: str, config: TailnetConfig | None = None) -> dict[str, Any]:
    """worker_spawn hook: join the worker bound to `key` after its first turn provisioned the container."""
    from .worker_plane import key_hash

    session = pool.get(key)
    khash = key_hash(key)
    if session is None:
        raise TailnetUnavailable("worker_not_bound")
    backend = getattr(pool, "backend", None)
    env_id = verified_environment_id(pool.asb, backend, session.thread_id)
    if env_id is None:
        raise TailnetUnavailable("container_not_ready")
    workers = TailnetWorkers(pool.home, pool.asb, config or TailnetConfig.from_env(), backend=backend)
    return workers.join(khash, env_id)


def leave_before_archive(pool: Any, khash: str, env_id: str | None) -> dict[str, Any] | None:
    """worker_plane hook (close, gc): leave the tailnet before the container stops. Never raises; a failed
    or unverified leave is recorded on the row (`leave_unverified`) for the reaper."""
    try:
        with pool.registry.lock:
            row = pool.registry.load().get(khash) or {}
        t = row.get("tailnet") if isinstance(row.get("tailnet"), dict) else None
        if not t or t.get("status") not in ("joined", "joining", "failed", "leave_unverified"):
            return None
        if env_id is None and row.get("status") in ACTIVE_STATES and isinstance(row.get("thread_id"), str):
            try:
                env_id = verified_environment_id(pool.asb, getattr(pool, "backend", None), row["thread_id"])
            except (BridgeError, OSError):
                env_id = None
        workers = TailnetWorkers(pool.home, pool.asb, TailnetConfig.from_env(), backend=getattr(pool, "backend", None))
        return workers.leave(khash, env_id, strict=False)
    except (BridgeError, OSError, ValueError) as exc:
        code = exc.code if isinstance(exc, BridgeError) else type(exc).__name__
        try:
            pool.registry.update(
                khash,
                lambda r: (
                    {**r, "tailnet": {**(r.get("tailnet") or {}), "status": "leave_unverified", "reason": code}}
                    if r
                    else r
                ),
            )
        except (BridgeError, OSError):
            pass
        return {"tailnet": {"status": "leave_unverified", "reason": code}, "verified_gone": False}


def registry_view(pool: Any, key: str) -> dict[str, Any] | None:
    """The safe tailnet view of a worker key's registry row (worker_close and agent views)."""
    from .worker_plane import key_hash

    try:
        with pool.registry.lock:
            row = pool.registry.load().get(key_hash(key)) or {}
    except (BridgeError, OSError):
        return None
    return safe_view(row.get("tailnet"))
