# SPDX-License-Identifier: 0BSD
"""Local stdio lease selection. Ownership, admission and recovery belong to the selected home."""

import re
import time
from concurrent.futures import CancelledError
from dataclasses import replace
from pathlib import Path

from . import compute_configurations, compute_session, dot_limits
from .auth import load_auth_file
from .cloud_worker_env import _pending_record, compute_config_name, worker_config_name
from .container_lock import ContainerLock, compute_root
from .diagnostic_state import revoked_sign_in
from .env_access import Environments, _HANDLE
from .errors import BridgeError, SignInMissing, ValidationError
from .slot_holders import local_holders


def capacity(home, tool, args, *, manager=None):
    """Count locally available published configurations. None means there is no publication evidence."""
    if tool == "env_start" and not args.get("draft"):
        gate = ContainerLock(home)
        if gate.holder() or gate.cooldown_left() or any(h["kind"] != "draft" for h in local_holders(home)):
            return 0
        if manager is not None:
            slot = manager.slot
            return int(not slot.holder() and slot.cooldown_left() <= 0)
        return 1
    record = _pending_record(home / ".dot_bridge" / "cloud-readiness.json")
    account = record.get("account")
    if manager is not None:
        root = compute_root(home, manager.asb)
        if root.name != account:
            return None
    elif account == "offline":
        root = home / ".dot_bridge" / "compute" / account
    elif isinstance(account, str) and re.fullmatch("[a-f0-9]{64}", account):
        root = Path.home() / ".dot_bridge" / "compute" / account
    else:
        return None
    accepts = compute_config_name if tool == "compute_up" else worker_config_name
    wanted = args.get("compute_configuration")
    names = {
        receipt["name"]: ident
        for ident, receipt in record.get("publications", {}).items()
        if isinstance(receipt, dict) and accepts(receipt.get("name")) and wanted in (None, receipt["name"])
    }
    if names:
        return len(compute_configurations.free(Environments(home, None, None), names, {}, root=root))
    return None


def _find(profile, value, *, worker=False):
    """Consult only local registries. No client, sign-in, admission or recovery while locating a lease."""
    from .dots_workers import worker_key
    from .mcp_profiles import _records
    from .worker_plane import key_hash

    home = profile.codex_home
    manager = Environments(home, None, None)
    name = value.removesuffix(compute_session.SUFFIX)
    if _HANDLE.fullmatch(name):
        if manager.record(name) is not None or (manager.path.parent / "released" / name).is_file():
            return name
    elif not worker:
        return compute_session.guest_aliases(manager.records(errors={})).get(name)
    else:
        for row in _records(home, "*.json"):
            if row["name"] == value:
                return value
            for helper in row.get("helpers") or ():
                key = worker_key(row, helper)
                if key == value or (re.fullmatch("[a-f0-9]{8,64}", value) and key_hash(key).startswith(value)):
                    return value
    return None


def _resolve(router, value, *, worker=False, required=True):
    matches = {}
    unreadable = []
    for label, profile in router.profiles.items():
        try:
            if handle := _find(profile, value, worker=worker):
                matches[label] = handle
        except (BridgeError, KeyError, ValueError, TypeError, OSError):
            unreadable.append(label)
    if len(matches) > 1:
        raise ValidationError(f"{value!r} exists on {', '.join(matches)}. Supply profile.")
    if unreadable:
        raise ValidationError(f"Cannot check the registry on {', '.join(unreadable)} for {value!r}. Supply profile.")
    if not matches:
        if not required:
            return None
        raise BridgeError(
            f"Unknown lease or worker {value!r}. Check compute_list or supply profile.", code="unknown_id"
        )
    return next(iter(matches.items()))


def _on_profile(router, label, args, ctx, handler):
    profile = router.profiles[label]
    ctx.profile_ctx = profile
    ctx.routed_profile = label
    if not profile.codex_home.is_dir():
        raise SignInMissing("Profile home is missing.")
    result = dict(handler(args, ctx), profile=label)
    step = result.get("next")
    if isinstance(step, dict) and step.get("tool", "").startswith(("compute_", "env_")):
        step.setdefault("arguments", {})["profile"] = label
    if "resources" in result:
        result["resources"] = [dict(row, profile=label) for row in result["resources"]]
    return result


def _inventory(router, args, ctx, handler):
    resources, summaries, errors = [], {}, {}
    for label in router.profiles:
        if ctx.cancel_event.is_set():
            raise CancelledError
        try:
            part = _on_profile(router, label, args, replace(ctx), handler)
        except (BridgeError, OSError) as exc:
            errors[label] = getattr(exc, "code", "unavailable")
            continue
        resources.extend(part.pop("resources", []))
        summaries[label] = part
    complete = not errors and not any(p.get("exit_code") for p in summaries.values())
    if not summaries:
        return dict(
            resources=[],
            count=0,
            profile_errors=errors,
            exit_code=1,
            error="Could not list any of the selected profiles.",
            code="upstream_unavailable",
            error_code="upstream_unavailable",
        )
    return dict(
        resources=resources,
        count=len(resources),
        profiles=summaries,
        profile_errors=errors,
        exit_code=int(not complete),
    )


def _start(dispatcher, tool, args, ctx, handler, *, labels=None):
    from .mcp_compute import environments

    router = dispatcher.router
    last = None
    remaining = {}
    for label in labels or router.profiles:
        home = router.profiles[label].codex_home
        if not (home / "auth.json").is_file():
            continue
        try:
            remaining[label] = capacity(home, tool, args)
        except (BridgeError, OSError, AttributeError, KeyError, ValueError, TypeError):
            continue
    if not remaining:
        raise SignInMissing("No selected profile has a readable configuration and sign-in.")

    while remaining:
        if ctx.cancel_event.is_set():
            raise CancelledError
        # Prefer evidence of free capacity, then an unobserved configuration. Check a stale
        # occupied receipt against the current account before treating it as a refusal.
        with router.lock:

            def rank(label):
                available = remaining[label]
                return (
                    available == 0,
                    available is None,
                    router.starting[label],
                    -(available or 0),
                    router.last_used[label],
                )

            label = min(remaining, key=rank)
            del remaining[label]
            router.starting[label] += 1
            router.last_used[label] = time.monotonic_ns()
        try:
            profile = router.profiles[label]
            home = profile.codex_home
            try:
                load_auth_file(home)
                if revoked_sign_in(home) or dot_limits.blocked(dot_limits.member_evidence(home)):
                    continue
                manager = environments(dispatcher, replace(ctx, profile_ctx=profile))
                if capacity(home, tool, args, manager=manager) == 0:
                    continue
            except (BridgeError, OSError, AttributeError, KeyError, ValueError, TypeError):
                continue
            result = _on_profile(router, label, args, ctx, handler)
            safe = (
                result.get("state") == "refused" and not result.get("handle") and result.pop("before_dispatch", False)
            )
            if not safe or not remaining:
                return result
            last = result
        except BridgeError as exc:
            if not getattr(exc, "before_dispatch", False) or exc.details.get("cleanup") or not remaining:
                raise
            last = exc
        finally:
            with router.lock:
                router.starting[label] -= 1
    if last is not None:
        if isinstance(last, BridgeError):
            raise last
        return last
    raise BridgeError("No signed-in profile has an available configuration without a refusal.", code="cloud_env_busy")


def call(dispatcher, tool, arguments, ctx, handler):
    router = dispatcher.router
    args = arguments.copy()
    selected = args.pop("profile", None)
    if tool == "compute_list" and not selected:
        return _inventory(router, args, ctx, handler)
    field = next((k for k in ("lease", "resume", "adopt_worker", "worker") if k in args), None)
    if field and not args[field]:
        raise ValidationError(f"{field} must name a lease or worker.")
    if field is None and tool in ("env_start", "compute_up") and selected in (None, "auto"):
        if tool != "compute_up" or "name" not in args:
            return _start(dispatcher, tool, args, ctx, handler)
        # Concurrent automatic creates of the same alias must see the first admission.
        # The durable record remains in the lease's own home.
        name = compute_session.lease_name(args["name"])
        with router.lock:
            if name in router.creating_leases:
                raise BridgeError("A compute start with this name is in progress.", code="compute_name_taken")
            router.creating_leases.add(name)
        try:
            existing = _resolve(router, name, required=False)
            return _start(dispatcher, tool, args, ctx, handler, labels=[existing[0]] if existing else None)
        finally:
            with router.lock:
                router.creating_leases.remove(name)
    if selected in (None, "auto"):
        if not field:
            if len(router.profiles) != 1:
                raise ValidationError(f"{tool} needs a profile when no lease or worker is named.")
            selected = next(iter(router.profiles))
        else:
            selected, args[field] = _resolve(router, args[field], worker=tool.startswith("env_"))
    return _on_profile(router, selected, args, ctx, handler)
