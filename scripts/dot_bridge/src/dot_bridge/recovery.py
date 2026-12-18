# SPDX-License-Identifier: 0BSD
"""Local status and generation-checked repair. Only an explicit managed recheck opens clients."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shlex
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from filelock import FileLock, Timeout

from . import dot_limits, gateway, install_mcp, sessions
from .errors import BridgeError
from .fileio import atomic_write_text
from .status import gateway_lease_active, lease_active

BAD = (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError, BridgeError, AttributeError, Timeout)


# Process-local operations publish no request, credential, model or account data.
# Independent sampling keeps diagnostic disk writes off request threads.
_live = {}
_guard = threading.Lock()
_LIFETIMES = {
    "credential_refresh": "120 seconds to fence",
    "catalog_refresh": "30 seconds",
    "quota_refresh": "20 seconds",
    "version_refresh": "600 seconds",
    "document_converter": "15 seconds",
    "delegation": "60 seconds after heartbeat loss",
}


@contextmanager
def track(home, kind):
    token = secrets.token_hex(16)
    with _guard:
        _live[token] = (home, kind, time.time())
    try:
        yield
    finally:
        with _guard:
            _live.pop(token, None)


def publish(home, instance):
    root = home / ".dot_bridge"
    path = root / "recovery-live.json"
    with _guard:
        items = {
            key: [kind, start] for key, (profile, kind, start) in _live.items() if profile == home or profile is None
        }
    if not items and not path.exists():
        return
    with FileLock(root / "recovery-live.lock", timeout=0):
        if gateway._read_record(root / "managed.json")["instance"] != instance:
            return
        if not items:
            path.unlink(missing_ok=True)
        else:
            atomic_write_text(path, json.dumps(dict(instance=instance, items=items)), private=True)


def _digest(*values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _generation(path):
    stat = path.stat()
    # A successor can reuse both size and mtime on Windows. Files that can
    # be repaired must match the observed bytes as well as the file ID.
    digest = None
    if path.suffix != ".lock":
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if not os.path.samestat(stat, os.fstat(stream.fileno())):
                raise OSError("Recovery generation changed")
    return (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, digest)


@dataclass(frozen=True)
class _Item:
    path: Path
    lock: Path
    kind: str
    key: str
    generation: tuple
    proof: str
    expiry: str
    check: str
    started: float | None = None

    @property
    def ref(self):
        return _digest(str(self.path), self.kind, self.key, self.generation)[:32]

    def public(self, home):
        scope = _digest(str(home), self.path.name, self.key)[:16]
        age = max(0, int(time.time() - (self.started or self.generation[2] / 1e9)))
        quoted = shlex.quote(str(home)) if os.name != "nt" else "'" + str(home).replace("'", "''") + "'"
        return dict(
            scope=scope,
            ref=self.ref,
            generation=self.ref,
            age_s=age,
            cause=self.kind,
            last_proof=self.proof,
            expiry=self.expiry,
            next_check=self.check,
            command=f"dot_bridge --codex-home {quoted} recovery reconcile {self.ref}",
        )


_FILES = {
    "recovery-live.json": "recovery-live.lock",
    "managed.json": "gateway.lock",
    "gateway-settings.json": "gateway.lock",
    "gateway-exit.json": "gateway.lock",
    "setup-cloud.json": "setup.lock",
    "backup-index.json": "setup.lock",
    "sessions.json": "sessions.lock",
    "dot_worker_limit.json": "dot_worker_limit.json.lock",
    "room-replies.json": "room-replies.lock",
}


def _inspect(home, path, lock):
    root = home / ".dot_bridge"
    if not path.is_file() or path.is_symlink() or path.parent.is_symlink():
        return
    stamp = _generation(path)
    name = path.name
    now = time.time()

    def item(kind, proof, expiry, check, key="", started=None):
        return _Item(path, lock, kind, key, stamp, proof, expiry, check, started)

    if gateway.lifecycle_marker(path):
        active = gateway_lease_active(root)
        yield item("gateway_marker", "lease held" if active else "lease free", "owner exit", "next lifecycle check")
        return
    if name.startswith(("stop-", "gateway-update-")):
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if name.startswith("circuit-"):
            if 0 < float(data) - now <= 10:
                yield item("upstream_circuit", "reported open", "10 seconds", "next admission")
            return
        if not isinstance(data, dict):
            raise ValueError
        if name == "recovery-live.json":
            if (
                not gateway_lease_active(root)
                or gateway._read_record(root / "managed.json")["instance"] != data["instance"]
                or now - stamp[2] / 1e9 > 60
            ):
                return
            for token, (kind, start) in data["items"].items():
                if kind in _LIFETIMES and isinstance(start, (int, float)) and 0 < start <= now:
                    yield _Item(
                        path, lock, kind, token, stamp, "owner observed", _LIFETIMES[kind], "next owner sample", start
                    )
        elif name == "managed.json":
            record = gateway._read_record(path)
            active = gateway_lease_active(root)
            if not active or any(record[k] != record["settings"].get(k) for k in ("mode", "port")):
                yield item(
                    "gateway_record", "lease held" if active else "lease free", "owner exit", "next lifecycle check"
                )
        elif name == "gateway-settings.json":
            try:
                gateway.gateway_settings(**data, environ={})
            except BAD:
                yield item("policy_review", "unrecognized settings", "operator policy", "next validated configuration")
        elif name == "gateway-exit.json":
            if (
                data["retry_at"] > now
                and gateway_lease_active(root)
                and gateway._read_record(root / "managed.json")["instance"] == data["instance"]
            ):
                yield item("listener_exit", "supervisor lease held", "30 seconds maximum", "supervisor retry")
        elif name == "setup-cloud.json":
            if data.get("ready") is not True or stamp[2] > now * 1e9:
                yield item("setup_due", "incomplete or future stamp", "next launch", "setup readiness check")
        elif name == "sessions.json":
            registry = sessions.ProjectSessionRegistry(home)
            for pid, row in registry._read_locked()["projects"].items():
                if not registry.valid_row(pid, row):
                    yield item("invalid_project", "invalid binding", "preserve binding", "project lookup", pid)
        elif name == "dot_worker_limit.json":
            for key, row in data["accounts"].items():
                if path == dot_limits._path(home, dot_limits.WORKER) and key != dot_limits.scope(home):
                    continue
                if not isinstance(row, dict) or not row.get("count"):
                    continue
                state = dot_limits._state(home, key, dot_limits.WORKER, now)
                if row.get("probe_until"):
                    yield item(
                        "probe",
                        "reservation recorded",
                        "600 seconds",
                        "next admission or 30 second sweep",
                        key,
                        row["probe_until"] - dot_limits.PROBE_SECONDS,
                    )
                if row.get("passes"):
                    yield item("fleet_pass", "single use", "300 seconds", "next pass check", key)
                if state.get("state") == "refused" and not state.get("probe_due"):
                    yield item(
                        "worker_refusal",
                        "refusal recorded",
                        "one hour from refusal",
                        state.get("retry_after"),
                        key,
                        row["at"],
                    )
        elif path.parent.name == "delegations":
            result = data["result"]
            if not result.get("finished_at") and not 0 <= now - stamp[2] / 1e9 < 60:
                yield item("delegation_uncertain", "heartbeat overdue", "60 seconds to fence", "completion checkpoint")
        elif name == "room-replies.json" or path.parent.name == "room-replies":
            if data["version"] != 1:
                raise ValueError
            rows = data["rows"] if name == "room-replies.json" else {data["key"]: data["row"]}
            if not isinstance(rows, dict):
                raise ValueError
            for key, row in rows.items():
                if (
                    name == "room-replies.json"
                    and re.fullmatch("[0-9a-f]{64}", key)
                    and (root / "room-replies" / (key + ".json")).is_file()
                ):
                    continue
                if not isinstance(row, dict) or type(row.get("count")) is not int or row["count"] <= 0:
                    yield item("room_pending", "reply unverified", "digest fence", "same keyed history lookup", key)
    except BAD:
        yield item("invalid_record", "unreadable evidence", "preserve until verified", "next locked read")


def _items(home):
    root = home / ".dot_bridge"
    paths = {root / name: root / lock for name, lock in _FILES.items()}
    shared = dot_limits._path(home, dot_limits.WORKER)
    paths[shared] = Path(str(shared) + ".lock")
    for glob, lock in (
        ("stop-*", "gateway.lock"),
        ("gateway-update-*", "gateway.lock"),
        ("circuit-*.json", "gateway.lock"),
        ("delegations/dlg_*.json", "delegations/results.lock"),
        ("room-replies/*.json", "room-replies.lock"),
    ):
        paths.update((path, root / lock) for path in root.glob(glob))
    for path, lock in paths.items():
        try:
            yield from _inspect(home, path, lock)
        except BAD:
            continue
    locks = {
        *paths.values(),
        home / "auth.lock",
        home / "dot_bridge_refresh.lock",
        root / "analytics.lock",
        root / "delegations/results.lock",
        *root.glob("room-turn*.lock"),
        *root.glob("locks/*.lock"),
    }
    for path in sorted(locks):
        try:
            if not path.is_symlink() and path.is_file() and lease_active(path):
                yield _Item(
                    path,
                    path,
                    "writer_active",
                    "",
                    _generation(path),
                    "OS lock held",
                    "owner release",
                    "next lock attempt",
                )
        except OSError:
            continue


def status(home):
    from .env_access import local_managed_recovery
    from .model_health import refused_models

    result = {"items": [item.public(home) for item in _items(home)]}
    if refused := refused_models(home):
        result["refused_models"] = refused
    managed = {}
    try:
        local_managed_recovery(home, managed)
    except BAD as exc:
        managed["recovery_status_error"] = getattr(exc, "code", type(exc).__name__)
    result["items"].extend(managed.get("managed_recovery", ()))
    if error := managed.get("recovery_status_error"):
        result["managed_recovery_error"] = error
    return result


def _repair(home, item):
    path = item.path
    root = home / ".dot_bridge"
    if item.kind in ("gateway_marker", "gateway_record"):
        if gateway_lease_active(root):
            return False
        if item.kind == "gateway_record":
            policy = json.loads((root / "gateway-settings.json").read_text(encoding="utf8"))
            gateway.gateway_settings(**policy, environ={})
        with FileLock(root / "gateway.owner", timeout=0):
            if _generation(path) != item.generation:
                return False
            path.unlink()
            return True
    if item.kind == "invalid_record" and path.name == "backup-index.json":
        return install_mcp._recover_index(home)
    if (
        item.kind == "invalid_record"
        and path.name == "gateway-settings.json"
        and not gateway_lease_active(root)
        and (saved := gateway._journal_policy(root))
    ):
        try:
            json.loads(path.read_text(encoding="utf8"))
        except json.JSONDecodeError:
            if _generation(path) == item.generation:
                atomic_write_text(path, json.dumps(saved, sort_keys=True), private=True)
                return True
        return False
    if item.kind == "invalid_record" and path.name == "room-replies.json":
        from .delegate import _legacy_rows

        restored = _legacy_rows(path)
        if _generation(path) == item.generation:
            sessions._atomic_write_json(path, dict(version=1, rows=restored))
            return True
    if item.kind in ("probe", "fleet_pass"):
        data = json.loads(path.read_text(encoding="utf8"))
        row = data["accounts"][item.key]
        now = time.time()
        if item.kind == "probe":
            updated = dot_limits._retire_probe(row, now)
        else:
            times = row.get("pass_times", {})
            pending = [v for v in row["passes"] if v in times and 0 <= now - times[v] < dot_limits.PASS_SECONDS]
            updated = dict(row, passes=pending, pass_times={v: times[v] for v in pending})
        if updated != row and _generation(path) == item.generation:
            data["accounts"][item.key] = updated
            atomic_write_text(path, json.dumps(data), private=True)
            return True
    return False


def reconcile(home, ref, *, base_url=None, asb_url=None, allow_direct_refresh=False):
    if re.fullmatch("model-[a-f0-9]{32}", ref):
        from .model_health import clear_refusal

        return clear_refusal(home, ref)
    if re.fullmatch("managed-[a-f0-9]{32}", ref):
        from .asb import AsbClient
        from .auth import AuthManager
        from .backend import DotsBackendClient
        from .env_access import Environments

        auth = AuthManager(home, allow_direct_refresh=allow_direct_refresh)
        with DotsBackendClient(auth, base_url=base_url) as backend, AsbClient(auth, asb_url=asb_url) as asb:
            return Environments(home, backend, asb).gc(recheck=ref)
    for item in _items(home):
        if item.ref != ref:
            continue
        return _recheck(home, item)
    return {"status": "stale", "ref": ref, "next_command": "dot_bridge recovery status"}


def _recheck(home, item):
    ref = item.ref
    if item.kind == "writer_active" or item.lock.is_symlink():
        return {"status": "blocked", "ref": ref}
    try:
        with FileLock(item.lock, timeout=0):
            if item not in _inspect(home, item.path, item.lock) or _generation(item.path) != item.generation:
                return {"status": "stale", "ref": ref}
            if _repair(home, item):
                return {"status": "cleared", "ref": ref}
    except BAD:
        pass
    return {"status": "blocked", "ref": ref}


SWEEP_SECONDS = 30
_SWEEP_FILES = ("backup-index.json", "room-replies.json", "dot_worker_limit.json")


def sweep(home, names=_SWEEP_FILES):
    """One bounded pass per journal. Never dispatch or clear a receipt by age."""
    root = home / ".dot_bridge"
    for name in names:
        try:
            path = dot_limits._path(home, dot_limits.WORKER) if name == "dot_worker_limit.json" else root / name
            for item in _inspect(home, path, path.parent / _FILES[name]):
                if (
                    item.kind in ("invalid_record", "probe", "fleet_pass")
                    and _recheck(home, item)["status"] == "cleared"
                ):
                    break  # The file now has a different generation.
        except BAD:
            continue


def start_checks(home, stop, instance):
    def sample():
        while not stop.is_set():
            try:
                publish(home, instance)
            except BAD:
                pass
            stop.wait(2)

    try:
        threading.Thread(target=sample, daemon=True, name="bridge-recovery-live").start()
    except RuntimeError:
        pass

    def run(name):
        while not stop.is_set():
            sweep(home, (name,))
            stop.wait(SWEEP_SECONDS)

    for name in _SWEEP_FILES:
        try:
            threading.Thread(target=run, args=(name,), daemon=True, name="bridge-recovery-" + name).start()
        except RuntimeError:
            # Admission checks are independent of the periodic checks.
            continue
