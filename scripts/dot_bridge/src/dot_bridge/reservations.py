# SPDX-License-Identifier: 0BSD
"""Inspect durable claims and settle a specific generation without stopping remote work."""

import hashlib
import json
import logging
import re
import time
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path

import httpx
from filelock import Timeout

from . import container_lock
from .container_lock import ContainerLock, _hash
from .errors import BridgeError
from .profile_locks import FileLock
from .slot_holders import holder, reservation_facts
from .upstream import request_deadline
from .status import _local_record
from .worker_plane import WorkerRegistry, _fork_owner

LOG = logging.getLogger(__name__)
UNAVAILABLE = (BridgeError, Timeout, OSError, ValueError, httpx.HTTPError)
COMMAND = "dot_bridge compute reservations"


@dataclass
class Claim:
    manager: object
    slot: ContainerLock
    held: dict
    row: dict
    kind: str

    @property
    def key(self):
        return self.held["worker"]

    @property
    def ref(self):
        # No path, session secret or service ID in the public receipt.
        data = json.dumps(
            [
                str(self.slot.dir),
                self.held,
                self.row.get("thread_id"),
                self.row.get("generation"),
                self.row.get("stop_environment_id"),
                self.row.get("environment_id"),
            ],
            sort_keys=True,
        )
        return hashlib.sha256(data.encode()).hexdigest()[:32]

    def describe(self):
        label = holder(self.manager.home, self.key, self.kind)
        return dict(ref=self.ref, holder=label, **reservation_facts(self.manager.home, self.slot, self.held, label))

    def observe(self):
        from .env_access import managed_environment_id, RECOVERY_BUDGET_S

        manager = self.manager
        with request_deadline(time.monotonic() + RECOVERY_BUDGET_S):
            if self.kind == "worker":
                env = self.row.get("stop_environment_id")
                if not env and self.row.get("thread_id") and manager.backend is not None:
                    env = managed_environment_id(manager.asb, manager.backend, self.row["thread_id"])
            else:
                env = self.row.get("environment_id")
            if "compute" in self.row:
                from .compute_draft import local

                local(manager, self.key, self.row, slot=self.slot)
            if env and manager.asb is not None:
                status = manager.service.status(env, timeout=RECOVERY_BUDGET_S)
                if not status.get("inferred"):
                    return status.get("phase") or "unknown"
        return "unknown"

    def release(self, reason, gate=None):
        try:
            return self._release(reason, gate)
        except Timeout:
            return False

    def _release(self, reason, gate):
        """Commit the decision before unlink. A cut leaves the exact receipt for the next look."""
        manager, slot = self.manager, self.slot
        worker = self.kind == "worker"
        if worker:
            registry = WorkerRegistry(manager.home / ".dot_bridge/workers")
            operation = gate or FileLock(str(registry.root / "managed.lock"), timeout=0)
            lock = registry.lock
        else:
            operation = manager._operation(self.key)
            lock = manager.lock
        with operation, lock.acquire(timeout=0), slot.mutex.acquire(timeout=0):
            if slot.holder() != self.held:
                return False
            if worker:
                rows = registry.load(repair=False)
                current = rows.get(self.key) or _owner_proof(registry, slot, self.held)
                proof = _local_record(registry.root / "managed-owner.json")
                if proof.get("session") == self.held["session"] and proof.get("host") != _hash(slot.host):
                    return False
                if current and current.get("status") in ("starting", "acquiring"):
                    return False
                live, guard = _fork_owner(registry, slot, self.held)
                if current and re.fullmatch("[a-f0-9]{32}", str(current.get("owner"))):
                    guard = registry.root / (current["owner"] + ".owner")
                if live == "alive":
                    return False
            else:
                current = manager.record(self.key)
                guard = manager.path.parent / (self.key + ".owner")
            if current != self.row:
                return False
            with FileLock(str(guard), timeout=0) if guard and guard.exists() else nullcontext():
                if (not worker or self.key in rows) and current.get("slot_release") != self.ref:
                    current["slot_release"] = self.ref
                    if worker:
                        current.update(compute_released=True, owner=None, owner_pid=None)
                        if current.get("status") != "archived":
                            current["status"] = "lost"
                        if reason == "service confirmed deletion":
                            current["container"] = "stopped"
                        registry.save(rows)
                    else:
                        current.update(reservation_released=True, state="unverified_stopped")
                        manager._store(self.key, current)
                if slot.release(session=self.held["session"], worker=self.key, stopped=True) != "released":
                    return False
                LOG.warning("Released reservation %s (%s)", self.ref, reason)
                if not worker and reason == "service confirmed deletion":
                    manager._remove_released(slot, self.key, confirmed_compute="compute" in current)
                else:
                    slot.settled(self.key)
                return True


def _owner_proof(registry, slot, held):
    proof = _local_record(registry.root / "managed-owner.json")
    if (proof.get("worker"), proof.get("session"), proof.get("account")) == (
        held["worker"],
        held.get("session"),
        slot.dir.parent.name,
    ):
        return dict(compute_account=proof["account"], compute_owner=proof["session"])


def claims(manager, root, *, workers_only=False, leases=None):
    """Join only an exact local worker generation or standalone lease to its account slot."""
    slot = ContainerLock.compute(root)
    held = slot.holder()
    if held and re.fullmatch("[a-f0-9]{64}", str(held.get("worker"))):
        registry = WorkerRegistry(manager.home / ".dot_bridge/workers")
        row = registry.load(repair=False).get(held["worker"]) or _owner_proof(registry, slot, held)
        if (
            row
            and row.get("compute_account") == root.name
            and row.get("compute_owner") == held.get("session")
            and held.get("session")
        ):
            yield Claim(manager, slot, held, row, "worker")
    if workers_only:
        return
    # An unreadable record keeps its slot, and hides no other one.
    for key, row in (manager.records(errors={}) if leases is None else leases).items():
        if row.get("account") != root.name or row.get("identity_conflict") or row.get("approval_conflict"):
            continue
        mode, config = row.get("mode"), row.get("environment_config_id")
        if mode == "fork":
            config = None
        elif mode != "draft" or not isinstance(config, str) or not config:
            continue
        slot = ContainerLock.compute(root, config)
        held = slot.holder()
        if held and held.get("session") == key == held.get("worker"):
            receipt = (row.get("compute") or {}).get("reservation")
            if receipt is None or receipt == held:
                yield Claim(manager, slot, held, row, mode)


def reconcile(manager, root, *, configs=None, workers_only=False, leases=None, ask=True, listing=False):
    """Probe outside all locks. An incomplete response, a stopped VM or an absent PID proves no deletion.

    `ask=False` only finishes a release that was cut off, without a request to the service.
    `listing`: a view that somebody can repeat each minute. It asks about the same reservation once in FENCE_AFTER_S,
    the time after which an unfinished cleanup counts as stuck. Whoever needs the slot asks at once."""
    if not root:
        return
    with suppress(*UNAVAILABLE):
        for claim in claims(manager, root, workers_only=workers_only, leases=leases):
            if claim.row.get("member_digest") not in (None, root.parent.name):
                continue
            if configs is not None and claim.kind == "draft" and claim.row["environment_config_id"] not in configs:
                continue
            with suppress(*UNAVAILABLE):
                if claim.row.get("slot_release") == claim.ref:
                    claim.release("interrupted release")
                elif not ask:
                    continue
                elif claim.kind == "worker" and claim.describe()["owner_liveness"] == "alive":
                    continue
                elif listing and not first_look(manager.home, claim.ref):
                    continue
                elif claim.observe() == "deleted" and container_lock.compute_root(manager.home, manager.asb) == root:
                    if not claim.release("service confirmed deletion") and listing:
                        first_look(manager.home, claim.ref, forget=True)


def first_look(home, ref, *, forget=False):
    """Whether nobody asked about this reservation lately. Noted before the request, so that a failed one counts."""
    from .env_access import FENCE_AFTER_S
    from .sessions import _atomic_write_json

    path, now = home / ".dot_bridge/reservation-looks.json", time.time()
    try:
        seen = {
            k: at for k, at in _local_record(path).items() if type(at) in (int, float) and 0 <= now - at < FENCE_AFTER_S
        }
    except (OSError, ValueError):
        seen = {}
    if ref in seen and not forget:
        return False
    seen.pop(ref, None) if forget else seen.update({ref: now})
    with suppress(OSError):
        _atomic_write_json(path, seen)
    return True


def reconcile_beside_gc(manager, root):
    """For `doctor`: only what the cleanup after it does not ask about, so no lease is looked at twice or too early."""
    leases = {}
    with suppress(*UNAVAILABLE):
        leases = {
            key: row
            for key, row in manager.records(errors={}).items()
            if row.get("slot_release")
            or row.get("state") == "running"
            and "compute" not in row
            and not row.get("guarded")
        }
    reconcile(manager, root, leases=leases, listing=True)


def recover_dead(manager, root, key, *, lease=None, gate=None):
    """Admission may bypass a stale owner only after a fresh deletion observation."""
    with suppress(*UNAVAILABLE):
        for claim in claims(manager, root, workers_only=lease is None, leases={key: lease}):
            if claim.key != key or claim.row.get("member_digest") not in (None, root.parent.name):
                continue
            if claim.row.get("slot_release") == claim.ref:
                return claim.release("interrupted release", gate)
            if (
                claim.describe()["owner_liveness"] == "dead"
                and claim.observe() == "deleted"
                and container_lock.compute_root(manager.home, manager.asb) == root
            ):
                return claim.release("service confirmed deletion", gate)
    return False


def observed_deleted(manager, root, key, row):
    """Reuse the listing's live status without a second service request."""
    with suppress(*UNAVAILABLE):
        for claim in claims(manager, root, leases={key: row}):
            if (
                claim.key == key
                and claim.row == row
                and row.get("member_digest") in (None, root.parent.name)
                and container_lock.compute_root(manager.home, manager.asb) == root
            ):
                return claim.release("service confirmed deletion")


def previous_claims(manager, root, leases=None, workers=None):
    """Credentials can change outside the bridge. Only follow accounts recorded by this profile."""
    registry = WorkerRegistry(manager.home / ".dot_bridge/workers")
    if workers is None:
        workers = registry.load(repair=False)
    accounts = {
        row.get("compute_account")
        for row in workers.values()
        if row.get("compute_owner") and (not row.get("compute_released") or row.get("slot_release"))
    }
    proof = _local_record(registry.root / "managed-owner.json")
    if proof.get("worker") not in workers:
        accounts.add(proof.get("account"))
    # Draft slots live directly under the workspace. A change of member alone
    # needs a warning too, but ordinary listings need no rescan of all drafts.
    if leases is None:
        leases = manager.records(errors={})
    for row in leases.values():
        if (not row.get("reservation_released") or row.get("slot_release")) and (
            row.get("account") != root.name
            or row.get("member_digest") not in (None, root.parent.name)
            or row.get("mode") == "fork"
        ):
            accounts.add(row.get("account"))
    base = Path.home() / ".dot_bridge/compute"
    seen = set()
    for account in accounts:
        if not isinstance(account, str) or not re.fullmatch("[0-9a-f]{64}", account):
            continue
        for previous in (base / account, *base.glob(f"members/*/{account}")):
            if previous.is_symlink() or previous.resolve() != previous:
                continue
            for claim in claims(manager, previous, leases=leases):
                member = claim.row.get("member_digest")
                same_member = not member or root.parent.name == member
                if (
                    claim.slot.dir
                    == ContainerLock.compute(
                        root, claim.row.get("environment_config_id") if claim.kind == "draft" else None
                    ).dir
                    and same_member
                ):
                    continue
                if claim.ref not in seen:
                    seen.add(claim.ref)
                    yield claim


def account_warnings(manager, root, leases=None, workers=None):
    """An external login can replace the credentials between any two invocations."""
    if root is None or root.name == "offline":
        return {}
    previous = []
    with suppress(*UNAVAILABLE):
        for claim in previous_claims(manager, root, leases, workers):
            info = claim.describe()
            label = info["holder"]
            previous.append(
                dict(
                    info,
                    inspect_command=COMMAND,
                    detail=(
                        f"Previous sign-in still holds {label['kind']} {label['handle']} in profile {label['profile']} "
                        f"since {info['acquired_at']}, owner process {info['owner_liveness']}. Run {COMMAND}."
                    ),
                )
            )
    return dict(previous_reservations=previous) if previous else {}


def inspections(manager, root, leases=None):
    for claim in claims(manager, root, leases=leases):
        member = claim.row.get("member_digest")
        if not member or member == root.parent.name:
            yield claim, False
    for claim in previous_claims(manager, root, leases):
        yield claim, True


def command(manager, release=None, *, yes=False):
    root = container_lock.compute_root(manager.home, manager.asb)
    result, errors = [], {}
    for claim, changed in inspections(manager, root, manager.records(errors=errors)):
        info = dict(claim.describe(), account_changed=changed)
        if release and info["ref"] != release:
            continue
        phase = "unknown"
        if claim.row.get("slot_release") == claim.ref and claim.release("interrupted release"):
            if release:
                return dict(info, state="released"), 0
            result.append(dict(info, state="released"))
            continue
        if not changed:
            with suppress(*UNAVAILABLE):
                phase = claim.observe()
        info["phase"] = phase
        if (
            phase == "deleted"
            and container_lock.compute_root(manager.home, manager.asb) == root
            and claim.release("service confirmed deletion")
        ):
            info.update(state="released")
        elif phase == "unknown" and info["owner_liveness"] != "alive":
            inspect = info["inspect_command"]
            prefix = inspect if inspect.endswith("compute reservations") else COMMAND
            info.update(
                next_call=f"{prefix} --release {claim.ref}",
                warning="Only the local reservation is released. Verify that the container is gone first.",
            )
            if release and not yes:
                info["next_call"] += " --yes"
                return dict(status="needs_confirmation", **info), 11
            if release and yes and claim.release("operator confirmed"):
                info.update(state="released")
                info.pop("next_call")
        if release:
            if info.get("state") == "released":
                return info, 0
            break
        result.append(info)
    if release:
        return dict(status="refused", detail=f"Reservation changed or still in use. Run {COMMAND}."), 1
    return dict(reservations=result, **({"errors": errors} if errors else {})), 0
