# SPDX-License-Identifier: 0BSD
"""Public slot labels. A shared reservation alone never authorizes disclosing its contents."""

import hashlib
import re

from .errors import BridgeError
from .profiles import discover_profiles
from .status import _local_record

_UNREADABLE = (OSError, ValueError, TypeError, AttributeError, BridgeError, RecursionError)
_LEASE = re.compile("env-[0-9a-f]{32}")
_WORKER = re.compile("[0-9a-f]{64}")
_NAME = re.compile("[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def _profiles():
    try:
        return {p.codex_home: p.name for p in discover_profiles()}
    except _UNREADABLE:
        return {}


def unknown_holder():
    return dict(handle=None, profile=None, kind="unverified")


def holder(home, handle, kind, *, profile=None):
    if not isinstance(kind, str):
        return unknown_holder()
    pattern = {"fork": _LEASE, "draft": _LEASE, "worker": _WORKER, "agent": _NAME}.get(kind)
    if not pattern or not isinstance(handle, str) or not pattern.fullmatch(handle):
        return unknown_holder()
    if kind == "worker":
        handle = handle[:12]
    return dict(handle=handle, profile=profile or _profiles().get(home) or "current", kind=kind)


def profile_holder(home, held):
    """The profile gate binds a named agent generation or a legacy standalone lease."""
    key = held.get("worker")
    if isinstance(key, str):
        root = home / ".dot_bridge"
        try:
            if _LEASE.fullmatch(key) and held.get("session") == key:
                row = _local_record(root / "env" / "leases.json").get(key, {})
                if "account" not in row and not row.get("reservation_released"):
                    return holder(home, key, row.get("mode"))
            elif _NAME.fullmatch(key):
                path = root / "agents" / (hashlib.sha256(key.encode()).hexdigest() + ".json")
                row = _local_record(path)
                if (
                    row.get("name") == key
                    and row.get("status") != "closed"
                    and row.get("id") == held.get("generation_id")
                    and row.get("slot_id") == held.get("slot_id")
                    and row.get("slot_owner") == held.get("session")
                    and held.get("session")
                    and held.get("generation_id")
                    and held.get("slot_id")
                ):
                    return holder(home, key, "agent")
        except _UNREADABLE:
            pass
    return unknown_holder()


def shared_holder(home, folder, held):
    """Join by account and exact claim in configured homes. Never return a raw session, path or config ID."""
    key, session = held.get("worker"), held.get("session")
    if not isinstance(key, str) or not isinstance(session, str) or not session:
        return unknown_holder()
    lease = key == session and _LEASE.fullmatch(key)
    if not lease and not _WORKER.fullmatch(key):
        return unknown_holder()
    homes = _profiles()
    homes.setdefault(home, "current")
    matches = []
    for candidate, profile in homes.items():
        root = candidate / ".dot_bridge"
        try:
            if lease:
                row = _local_record(root / "env" / "leases.json").get(key, {})
                if row.get("account") != folder.parent.name or row.get("reservation_released"):
                    continue
                kind = row.get("mode")
                if kind == "draft":
                    config = row.get("environment_config_id")
                    if not config or folder.name != "draft-" + hashlib.sha256(config.encode()).hexdigest():
                        continue
                elif kind != "fork" or folder.name != "fork":
                    continue
            else:
                row = _local_record(root / "workers" / "registry.json").get("workers", {}).get(key, {})
                if folder.name != "fork" or row.get("compute_released"):
                    continue
                if not row:
                    # Acquisition publishes the owner receipt before the worker registry.
                    proof = _local_record(root / "workers" / "managed-owner.json")
                    if (proof.get("account"), proof.get("worker"), proof.get("session")) != (
                        folder.parent.name,
                        key,
                        session,
                    ):
                        continue
                elif row.get("compute_account") != folder.parent.name or row.get("compute_owner") != session:
                    continue
                kind = "worker"
            matches.append(holder(candidate, key, kind, profile=profile))
        except _UNREADABLE:
            continue
    return matches[0] if len(matches) == 1 else unknown_holder()


def journal_holders(home, gate, leases, workers):
    """Use the same bounded snapshot as the counts in local status."""
    result = []
    if gate.get("state") in ("held", "stopping"):
        result.append(profile_holder(home, gate))
    profile = _profiles().get(home, "current") if leases or workers else None
    for key, row in leases.items():
        if not isinstance(row, dict) or row.get("reservation_released") or row.get("release_pending"):
            continue
        if row.get("state") in ("running", "starting", "cleanup_pending"):
            item = holder(home, key, row.get("mode"), profile=profile)
            if item not in result:
                result.append(item)
    for key, row in workers.items():
        if not isinstance(row, dict) or row.get("compute_released"):
            continue
        if row.get("compute_owner") or (
            (row.get("environment") or {}).get("mode") == "managed"
            and row.get("status") in ("active", "idle", "archiving", "archive_failed")
        ):
            result.append(holder(home, key, "worker", profile=profile))
    return result


def local_holders(home):
    """Quota snapshots use journal evidence only, without opening credentials."""
    root = home / ".dot_bridge"
    try:
        return journal_holders(
            home,
            _local_record(root / "managed-container.json"),
            _local_record(root / "env" / "leases.json"),
            _local_record(root / "workers" / "registry.json").get("workers", {}),
        )
    except _UNREADABLE:
        return []
