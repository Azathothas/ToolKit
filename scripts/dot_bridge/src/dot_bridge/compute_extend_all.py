# SPDX-License-Identifier: 0BSD
"""Extend the kept leases on this PC through their owning profiles."""

from . import compute_lifecycle as life
from .asb import AsbClient
from .auth import AuthManager
from .backend import DotsBackendClient
from .compute_admission import prefix
from .compute_draft import grant_ended, other_build, service_time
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
            now = service_time()
            for handle, row in rows.items():
                member = row.get("compute") or {}
                try:
                    keep = member.get("keep")
                    # A machine that was replaced has no promise any more, and the user is told.
                    gone = keep and not keep.get("off") and life.another_machine(member)
                    active = (life.promised(row) or 0) > now if keep else False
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

            def extend(manager, handle):
                try:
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
                # A grant that is over and an answer that will not change: nothing is left to save.
                if result["exit_code"] and grant_ended(rows[handle]) and result.get("error_class") != "transient":
                    why = f"it has expired ({result.get('reason')})."
                    results.append(skipped(profile, names[handle], handle, why))
                    continue
                results.append({**result, "handle": handle, "name": f"{profile}/{names[handle]}"})
        except Exception as exc:
            failure = life._refused({}, exc)
            for name in names.values() or [None]:
                results.append({**failure, "name": f"{profile}/{name}" if name else profile, "exit_code": 1})
    return {"machines": results}, int(any(row["exit_code"] for row in results))
