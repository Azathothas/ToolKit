# SPDX-License-Identifier: 0BSD
"""Extend the kept leases on this PC through their owning profiles."""

from . import compute_lifecycle as life
from .asb import AsbClient
from .auth import AuthManager
from .backend import DotsBackendClient
from .compute_admission import prefix
from .compute_draft import other_build
from .compute_maintenance import ensure_for_leases
from .compute_session import alias_of
from .env_access import Environments
from .msys_paths import bridge_command


def skipped(profile, name, handle, why):
    return {
        "name": f"{profile}/{name}",
        "handle": handle,
        "exit_code": 0,
        "skipped": True,
        "detail": f"Skipped: {why}",
    }


def extend_kept(context, args):
    profiles = {profile.codex_home: profile.name for profile in context.discovered}
    profiles.setdefault(context.codex_home, context.name)
    results = []
    for home, profile in profiles.items():
        names = {}
        try:
            errors = {}
            local = Environments(home, None, None)
            rows = local.records(errors=errors)
            for key, reason in errors.items():
                results.append(dict(name=f"{profile}/{key}", exit_code=1, reason=reason))
            now = life.recent_service_time(life.CLOCK_SKEW_TTL_SECONDS)
            for handle, row in rows.items():
                member = row.get("compute") or {}
                try:
                    keep = member.get("keep")
                    # A machine that was replaced has no promise any more, and the user is told.
                    gone = keep and not keep.get("off") and life.another_machine(member)
                    until = life.promised(row) if keep else None
                    active = until is not None and until > (now if now is not None else 0)
                except (TypeError, ValueError, AttributeError):
                    results.append(
                        dict(
                            name=f"{profile}/{handle}",
                            exit_code=1,
                            reason="invalid_registry",
                            detail="The keep record is unreadable. Inspect this lease with compute status.",
                        )
                    )
                    continue
                if active or gone:
                    name = alias_of(member) or handle
                    if other_build(row) or member.get("class") != "dot_draft":
                        results.append(skipped(profile, name, handle, "another build of dot_bridge looks after it."))
                    elif row.get("state") != "running":
                        why = f"it does not run now (state {row.get('state') or 'unknown'})."
                        results.append(skipped(profile, name, handle, why))
                    elif gone:
                        why = "the machine was replaced, so nothing can renew it."
                        results.append(skipped(profile, name, handle, why))
                    elif (
                        local._stop_request(handle).exists()
                        or row.get("release_pending")
                        or member.get("replacement_old")
                        or member.get("replacement_retire")
                    ):
                        # With the profile: the same name can be another lease here.
                        alone = bridge_command([*prefix(local), "extend", name, "--to-most"])
                        why = f"its end or replacement has begun. For this one alone: {alone}."
                        results.append(skipped(profile, name, handle, why))
                    else:
                        names[handle] = name
            if not names:
                continue
            ensure_for_leases(local, records=rows)

            def extend(manager, handle):
                try:
                    row = rows[handle]
                    until = life.promised(row)
                    if until != life.FOREVER:
                        current = life.recent_service_time(life.CLOCK_SKEW_TTL_SECONDS)
                        if current is None:
                            life.local(manager, handle, row)
                            current = life.renewal_clock(manager, row)
                        if until <= current:
                            return {"reason": "keep_ended"}, 0
                    return life.compute_extend(manager, handle)
                except Exception as exc:  # Client setup or a damaged record must not hide other results.
                    return life._refused(life.result(manager.home, handle), exc), 1

            auth = AuthManager(home, allow_direct_refresh=args.allow_direct_refresh)
            with (
                DotsBackendClient(auth, base_url=args.base_url) as backend,
                AsbClient(auth, asb_url=args.asb_url) as asb,
            ):
                batch, _ = life.for_each(Environments(home, backend, asb), list(names), extend)
            for handle, result in zip(names, batch["machines"], strict=True):
                if result.get("reason") == "keep_ended":
                    continue
                # Only the live result can establish expiry, even if the recorded grant is in the past.
                if result["exit_code"] and result.get("reason") in ("lease_expired", "machine_deleted"):
                    why = result.get("detail") or result["reason"]
                    results.append(skipped(profile, names[handle], handle, why))
                    continue
                results.append({**result, "handle": handle, "name": f"{profile}/{names[handle]}"})
        except Exception as exc:
            failure = life._refused({}, exc)
            for name in names.values() or [None]:
                results.append({**failure, "name": f"{profile}/{name}" if name else profile, "exit_code": 1})
    return {"machines": results}, int(any(row["exit_code"] for row in results))
