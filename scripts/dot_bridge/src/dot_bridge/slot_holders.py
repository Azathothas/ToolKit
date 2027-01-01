# SPDX-License-Identifier: 0BSD
"""Public slot labels. A shared reservation alone never authorizes disclosing its contents."""

import hashlib
import re
from pathlib import Path

from .container_lock import ContainerLock
from .errors import BridgeError
from .profiles import discover_profiles
from .status import _local_record

_UNREADABLE = (OSError, ValueError, TypeError, AttributeError, BridgeError, RecursionError)
_LEASE = re.compile("env-[0-9a-f]{32}")
_WORKER = re.compile("[0-9a-f]{64}")
_NAME = re.compile("[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def _profiles():
    try:
        homes = {}
        for profile in discover_profiles():
            home = profile.codex_home
            homes[home] = None if home in homes else profile.name
        return homes
    except _UNREADABLE:
        return None


def holder_profile(home):
    homes = _profiles()
    return homes.get(home, "current") if homes is not None else None


def profile_name(home):
    """The name that the user gave this profile."""
    return holder_profile(home) or "current"


def unknown_holder():
    return dict(handle=None, profile=None, kind="unverified")


def visible_holder(label, owned, *, http):
    if label.get("kind") in ("draft", "fork"):
        if label.get("handle") in owned:
            return dict(handle=label["handle"], profile="current", kind=label["kind"]) if http else label
    elif not http:
        return label
    return unknown_holder()


def scoped_quota(quota, owned=(), *, http=True):
    """HTTP routes without a compute session can report occupancy only. Keep the local snapshot intact."""
    if not isinstance(quota, dict) or "holders" not in quota:
        return quota
    return dict(quota, holders=[visible_holder(label, owned, http=http) for label in quota["holders"]])


def holder(home, handle, kind, *, profile=None):
    if not isinstance(kind, str):
        return unknown_holder()
    pattern = {"fork": _LEASE, "draft": _LEASE, "worker": _WORKER, "agent": _NAME}.get(kind)
    if not pattern or not isinstance(handle, str) or not pattern.fullmatch(handle):
        return unknown_holder()
    if kind == "worker":
        handle = handle[:12]
    if profile is None:
        profile = holder_profile(home)
    if profile is None:
        return unknown_holder()
    return dict(handle=handle, profile=profile, kind=kind)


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


def same_draft_member(home, candidate, folder, member_root, row):
    """Draft locks can be shared by distinct workspace members."""
    if folder.parent == candidate / ".dot_bridge" / "compute" / "offline":
        return True
    context = (row.get("compute") or {}).get("context") or {}
    principal = row.get("member_digest") or context.get("principal")
    if not principal:
        return candidate == home
    if context and (
        context.get("profile") != str(candidate.resolve())
        or context.get("principal") != principal
        or context.get("account") != folder.parent.name
    ):
        return False
    return bool(member_root and member_root.parent.parent.name == "members" and principal == member_root.parent.name)


def shared_holder(home, folder, held, *, member_root=None):
    """Join by account and exact claim in configured homes. Never return a raw session, path or config ID."""
    key, session = held.get("worker"), held.get("session")
    if not isinstance(key, str) or not isinstance(session, str) or not session:
        return unknown_holder()
    lease = key == session and _LEASE.fullmatch(key)
    if not lease and not _WORKER.fullmatch(key):
        return unknown_holder()
    homes = _profiles()
    if homes is None:
        return unknown_holder()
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
                if row.get("release_pending") and _release_receipt(row) != held:
                    return unknown_holder()
                if kind == "draft":
                    config = row.get("environment_config_id")
                    if not same_draft_member(home, candidate, folder, member_root, row):
                        continue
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
            if (
                candidate != home
                and folder.name == "fork"
                and folder.parent.parent.parent.name != "members"
                and folder.parent != home / ".dot_bridge" / "compute" / "offline"
            ):
                continue
            matches.append(holder(candidate, key, kind, profile=profile) if profile else unknown_holder())
        except _UNREADABLE:
            return unknown_holder()
    return matches[0] if len(matches) == 1 else unknown_holder()


def _release_receipt(row):
    return row["compute"].get("reservation") if "compute" in row else row.get("release_receipt")


def lease_holds_slot(home, key, row):
    if row.get("reservation_released"):
        return False
    if not row.get("release_pending"):
        return True
    # A release intent is persisted before the durable slot is cleared. Compare the
    # original receipt, including its acquisition time, without opening credentials.
    workspace = row.get("account")
    config = row.get("environment_config_id")
    if not isinstance(workspace, str) or row.get("mode") not in ("draft", "fork"):
        return False
    if row["mode"] == "fork":
        config = None
    elif not isinstance(config, str) or not config:
        return False
    if workspace == "offline":
        root = home / ".dot_bridge" / "compute" / workspace
    elif _WORKER.fullmatch(workspace):
        base = Path.home() / ".dot_bridge" / "compute"
        member = row.get("member_digest")
        if config is None and member:
            if not isinstance(member, str) or not _WORKER.fullmatch(member):
                return False
            base = base / "members" / member
        root = base / workspace
    else:
        return False
    receipt = _release_receipt(row)
    try:
        held = ContainerLock.compute(root, config).holder() or {}
        entries = (held, *held.get("retiring", []))
        if receipt is None and "compute" not in row:
            # Older standalone journals have only the lease key. Count the occupied slot anonymously.
            return any(entry.get("session") == key == entry.get("worker") for entry in entries)
        return (
            isinstance(receipt, dict) and receipt.get("session") == key == receipt.get("worker") and receipt in entries
        )
    except _UNREADABLE:
        return False


def journal_holders(home, gate, leases, workers):
    """Use the same bounded snapshot as the counts in local status."""
    result = []
    if gate.get("state") in ("held", "stopping"):
        result.append(profile_holder(home, gate))
    homes = _profiles() if leases or workers else None
    profile = homes.get(home, "current") if homes is not None else None
    for key, row in leases.items():
        if not isinstance(row, dict) or not lease_holds_slot(home, key, row):
            continue
        if row.get("state") in ("running", "starting", "cleanup_pending"):
            item = holder(home, key, row.get("mode"), profile=profile)
            if row.get("release_pending") and not _release_receipt(row):
                item = unknown_holder()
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


def profile_visible_leases(home):
    """An MCP caller may see profile launches, or its own session-bound leases."""
    try:
        homes = _profiles()
        if homes is None or homes.get(home, "current") is None:
            return set()
        leases = _local_record(home / ".dot_bridge" / "env" / "leases.json")
        return {
            key
            for key, row in leases.items()
            if not row.get("owner") and ("compute" not in row or row["compute"].get("session_bound") is False)
        }
    except _UNREADABLE:
        return set()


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


INSPECT = "dot_bridge compute list --json"


def reservation_facts(home, lock, held, label):
    """Only check process evidence in the verified holder's profile."""
    from .worker_plane import WorkerRegistry, _fork_owner, owner_locked
    from .container_lock import _hash, _pid_alive

    live = "unknown"
    try:
        profile = label.get("profile")
        candidate = (
            home
            if profile == holder_profile(home)
            else next((p for p, name in (_profiles() or {}).items() if name == profile), None)
        )
        if candidate and label.get("handle"):
            root = candidate / ".dot_bridge"
            if label["kind"] == "worker":
                registry = WorkerRegistry(root / "workers")
                live, _ = _fork_owner(registry, lock, held)
                row = _local_record(registry.path).get("workers", {}).get(held["worker"], {})
                owner = row.get("owner")
                if (
                    row.get("compute_owner") == held.get("session")
                    and isinstance(owner, str)
                    and re.fullmatch("[a-f0-9]{32}", owner)
                ):
                    live = "alive" if owner_locked(registry.root / (owner + ".owner")) else "dead"
            elif label["kind"] == "agent" and held.get("host_hash") == _hash(lock.host) and held.get("pid"):
                live = "alive" if _pid_alive(held["pid"]) else "dead"
            elif label["kind"] in ("fork", "draft"):
                lease = root / "env" / (label["handle"] + ".owner")
                if lease.exists():
                    live = "alive" if owner_locked(lease) else "dead"
    except (*_UNREADABLE, OverflowError):
        pass
    profile = label.get("profile")
    inspect = INSPECT
    if label.get("kind") != "agent" and isinstance(profile, str) and profile != "current" and _NAME.fullmatch(profile):
        inspect = f"dot_bridge --profile {profile} compute reservations"
    return dict(acquired_at=held.get("acquired_at"), owner_liveness=live, inspect_command=inspect)


def reservation_text(info):
    label = info.get("holder")
    if not isinstance(label, dict):
        label = {}
    return (
        f"{label.get('kind', 'worker')} {label.get('handle') or 'unknown'}, profile {label.get('profile') or 'unknown'}, "
        f"since {info.get('acquired_at') or 'unknown'}, owner process {info.get('owner_liveness', 'unknown')}. Run {info.get('inspect_command', INSPECT)}."
    )


def reservation_info(home, root, config=None):
    lock = ContainerLock.compute(root, config)
    held = lock.holder() or {}
    label = shared_holder(home, lock.dir, held, member_root=root)
    return dict(holder=label, **reservation_facts(home, lock, held, label))


def contention(lock, held, home=None):
    """An atomic acquisition can lose even after a successful preview."""
    if lock.durable:
        root = lock.dir.parent
        if home is None:
            from .profiles import default_codex_home

            home = (
                root.parent.parent.parent
                if root.name == "offline" and root.parent.name == "compute"
                else default_codex_home()
            )
        label = shared_holder(home, lock.dir, held, member_root=root)
    else:
        home = lock.dir.parent
        label = profile_holder(home, held)
    return dict(holder=label, **reservation_facts(home, lock, held, label))


def draft_description(home, asb, config):
    from .container_lock import compute_root

    return reservation_text(reservation_info(home, compute_root(home, asb), config))
