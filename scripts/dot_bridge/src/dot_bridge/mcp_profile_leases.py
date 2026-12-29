# SPDX-License-Identifier: 0BSD
"""Local stdio lease selection. Ownership, admission and recovery belong to the selected home."""

import json
import re
import time
from concurrent.futures import CancelledError
from dataclasses import replace
from pathlib import Path

from filelock import Timeout

from . import agent_spec, compute_configurations, compute_session, dot_limits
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
        return compute_session.guest_aliases(manager.records()).get(name)
    else:
        for row in _records(home, "*.json", strict=True):
            if row["name"] == value:
                return value
            for helper in row.get("helpers") or ():
                key = worker_key(row, helper)
                if key == value or (re.fullmatch("[a-f0-9]{8,64}", value) and key_hash(key).startswith(value)):
                    return value
    return None


def _resolve(router, value, *, worker=False, required=True):
    def inspect(label):
        try:
            return _find(router.profiles[label], value, worker=worker)
        except (KeyError, ValueError, TypeError) as exc:
            raise BridgeError("Invalid ownership record.", code="invalid_registry") from exc

    found, unreadable = router._sample(
        router.profiles, "lease owners", inspect, concurrency=agent_spec.MAX_RUNNING_WORKERS
    )
    matches = {label: found[label] for label in router.profiles if found.get(label)}
    if len(matches) > 1:
        raise ValidationError(f"{value!r} exists on {', '.join(matches)}. Supply profile.")
    if unreadable:
        labels = [label for label in router.profiles if label in unreadable]
        raise BridgeError(
            f"Cannot check the registry on {', '.join(labels)} for {value!r}. Supply profile.",
            code=unreadable[labels[0]],
        )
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
    def inventory(label):
        if ctx.cancel_event.is_set():
            raise CancelledError
        return _on_profile(router, label, args, replace(ctx), handler)

    from . import mcp_profiles

    # The operation name separates the two kinds: a slow service read must not refuse a local one.
    offline = bool(args.get("offline"))
    parts, errors = router._sample(
        router.profiles,
        "compute_list offline" if offline else "compute_list",
        inventory,
        seconds=None if offline else mcp_profiles.PROFILE_LIST_SECONDS,
    )
    resources, summaries = [], {}
    for label in router.profiles:
        if label not in parts:
            continue
        part = parts[label]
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


def _safe_refusal(result):
    return (
        result.get("state") == "refused"
        and result.get("before_dispatch")
        and not any(result.get(key) for key in ("handle", "worker", "cleanup"))
    )


def _start(dispatcher, tool, args, ctx, handler, *, labels=None):
    from .mcp_compute import environments

    router = dispatcher.router
    last = None
    labels = labels or router.profiles
    kind = (tool, args.get("compute_configuration"), bool(args.get("draft")))

    def inspect(label):
        home = router.profiles[label].codex_home
        try:
            if not (home / "auth.json").is_file():
                return "signed out"
            if label in router.inspected:
                load_auth_file(home)
            lock = Environments(home, None, None).lock
            if Path(lock.lock_file).is_file():
                with lock.acquire(timeout=0):
                    pass
            return capacity(home, tool, args)
        except Timeout:
            return "busy"
        except (BridgeError, OSError, AttributeError, KeyError, ValueError, TypeError):
            return "signed out"

    def verify(label):
        profile = router.profiles[label]
        try:
            home = profile.codex_home
            load_auth_file(home)
            if revoked_sign_in(home) or dot_limits.blocked(dot_limits.member_evidence(home)):
                return False
            manager = environments(dispatcher, replace(ctx, profile_ctx=profile))
            return capacity(profile.codex_home, tool, args, manager=manager) != 0
        except (BridgeError, OSError, AttributeError, KeyError, ValueError, TypeError):
            return False

    began = time.monotonic()
    observed, incomplete = router.sample_capacity(labels, ("lease", kind), inspect)
    # The first look shows how fast this computer is now. A home that hangs in the second one gives way to the next.
    verify_seconds = max(1, 3 * (time.monotonic() - began))
    incomplete |= "busy" in observed.values()
    remaining = {label: value for label, value in observed.items() if value not in ("signed out", "busy")}
    if not remaining and not incomplete:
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

            ordered = sorted(remaining, key=rank)
            label = ordered[0]
            if len(ordered) == 1:
                reason = "only responding profile" if incomplete else "only candidate"
            else:
                reasons = (
                    "available configuration",
                    "published configuration",
                    "fewer starts in progress",
                    "more free configurations",
                    "longest idle",
                )
                reason = next(
                    (why for a, b, why in zip(rank(label), rank(ordered[1]), reasons) if a != b), "profile order"
                )
            del remaining[label]
            router.starting[label] += 1
            router.last_used[label] = time.monotonic_ns()
        try:
            try:
                checked, _ = router.sample_capacity([label], ("verify lease", kind), verify, seconds=verify_seconds)
            except BridgeError as exc:
                if exc.code != "busy":
                    raise
                incomplete = True
                continue
            if not checked[label]:
                continue
            if ctx.cancel_event.is_set():
                raise CancelledError
            result = _on_profile(router, label, args, ctx, handler)
            result["profile_reason"] = reason
            safe = _safe_refusal(result)
            result.pop("before_dispatch", None)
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
    if incomplete and last is None:
        raise BridgeError("Profile capacity is busy. Retry the same request.", code="busy")
    if last is not None:
        if isinstance(last, BridgeError):
            raise last
        return last
    raise BridgeError("No signed-in profile has an available configuration without a refusal.", code="cloud_env_busy")


def _create(dispatcher, tool, args, ctx, handler, selected):
    router = dispatcher.router
    if tool == "compute_up" and "name" in args:
        name = compute_session.lease_name(args["name"])
        with router.name_locks(["compute:" + name]):
            existing = _resolve(router, name, required=False)
            if selected not in (None, "auto"):
                if existing and existing[0] != selected:
                    raise BridgeError(f"This name belongs to {existing[0]}.", code="compute_name_taken")
                return _on_profile(router, selected, args, ctx, handler)
            return _start(dispatcher, tool, args, ctx, handler, labels=[existing[0]] if existing else None)
    if selected in (None, "auto"):
        return _start(dispatcher, tool, args, ctx, handler)
    return _on_profile(router, selected, args, ctx, handler)


def _keyed_create(dispatcher, tool, args, ctx, handler, selected, key):
    router = dispatcher.router
    # Bind the arguments independently of JSON field order and the client entry's profile labels.
    identity = json.dumps([tool, {k: v for k, v in args.items() if k != "verbose"}], sort_keys=True)
    with router._binding(["lease", key], identity) as (save, record):
        if home := record.get("home"):
            label = next((k for k, p in router.profiles.items() if str(p.codex_home) == home), None)
            if not label or selected not in (None, "auto", label):
                raise ValidationError("The original request_key belongs to a different profile.")
            ctx.profile_ctx = router.profiles[label]
            ctx.routed_profile = label
            router.check_bound_login(record, ctx.profile_ctx.codex_home)
            if receipt := record.get("receipt"):
                return dict(receipt, profile=label, profile_reason="request_key", replayed=True)
            raise BridgeError(
                f"The original start on {label} has no confirmed receipt. Inspect that profile before starting again.",
                code="submission_unresolved",
            )

        def submit(arguments, routed):
            home = str(routed.profile_ctx.codex_home)
            login = dot_limits.scope(routed.profile_ctx.codex_home)
            save(home, login=login)  # A crash or a lost reply must never cause a second start.
            try:
                result = handler(arguments, routed)
            except BridgeError as exc:
                if getattr(exc, "before_dispatch", False) and not exc.details.get("cleanup"):
                    save(None)
                raise
            if result.get("handle") or result.get("worker"):
                fields = (
                    "schema",
                    "handle",
                    "worker",
                    "mode",
                    "state",
                    "status",
                    "exit_code",
                    "code",
                    "reason",
                    "error_code",
                    "error",
                )
                save(home, login=login, receipt={k: result[k] for k in fields if k in result})
            elif _safe_refusal(result):
                save(None)
            return result

        return _create(dispatcher, tool, args, ctx, submit, selected)


def call(dispatcher, tool, arguments, ctx, handler):
    router = dispatcher.router
    args = arguments.copy()
    selected = args.pop("profile", None)
    if tool == "compute_list" and not selected:
        return _inventory(router, args, ctx, handler)
    field = next((k for k in ("lease", "resume", "adopt_worker", "worker") if k in args), None)
    if field and not args[field]:
        raise ValidationError(f"{field} must name a lease or worker.")
    if tool in ("compute_up", "env_start"):
        if "request_key" in args:
            key = args.pop("request_key")
            if field or not key.strip() or len(key) > 128:
                raise ValidationError("Use a non-empty request_key of at most 128 characters for a new lease.")
            return _keyed_create(dispatcher, tool, args, ctx, handler, selected, key)
        if field is None:
            return _create(dispatcher, tool, args, ctx, handler, selected)
    if selected in (None, "auto"):
        if not field:
            if len(router.profiles) != 1:
                raise ValidationError(f"{tool} needs a profile when no lease or worker is named.")
            selected = next(iter(router.profiles))
        else:
            selected, args[field] = _resolve(router, args[field], worker=tool.startswith("env_"))
    return _on_profile(router, selected, args, ctx, handler)
