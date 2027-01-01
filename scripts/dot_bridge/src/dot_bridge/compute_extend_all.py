# SPDX-License-Identifier: 0BSD
"""Extend the kept leases on this PC through their owning profiles."""

from . import compute_lifecycle as life
from .asb import AsbClient
from .auth import AuthManager
from .backend import DotsBackendClient
from .compute_draft import other_build, service_time
from .compute_session import alias_of
from .env_access import Environments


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
                    active = (life.promised(row) or 0) > now if member.get("keep") else False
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
                if (
                    row.get("state") == "running"
                    and member.get("class") == "dot_draft"
                    and not other_build(row)
                    and active
                ):
                    name = alias_of(member) or handle
                    if (
                        local._stop_request(handle).exists()
                        or row.get("release_pending")
                        or member.get("replacement_old")
                        or member.get("replacement_retire")
                    ):
                        why = f"its end or replacement has begun. For this one alone: compute extend {name} --to-most."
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
                results.append({**result, "handle": handle, "name": f"{profile}/{names[handle]}"})
        except Exception as exc:
            failure = life._refused({}, exc)
            for name in names.values() or [None]:
                results.append({**failure, "name": f"{profile}/{name}" if name else profile, "exit_code": 1})
    return {"machines": results}, int(any(row["exit_code"] for row in results))
