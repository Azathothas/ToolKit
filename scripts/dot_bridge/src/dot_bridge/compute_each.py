# SPDX-License-Identifier: 0BSD
"""Run one bounded SSH command per lease, through the owning profile."""

import time
from concurrent.futures import ThreadPoolExecutor

from . import compute_calls, compute_top
from .asb import AsbClient
from .auth import AuthManager
from .backend import DotsBackendClient
from .env_access import Environments


def each(context, args):
    errors, work, spare = {}, [], []
    homes = {context.codex_home: context.name}
    if not args.this_profile:
        for profile in context.discovered:
            homes.setdefault(profile.codex_home, profile.name)
    for place, profile in homes.items():
        rows, unread = compute_top.profile_machines(place, profile, time.time())
        errors.update(unread)
        # A spare machine of `compute up --count` ends soon, so nothing goes there that nobody asked for by name.
        spare.extend(row["name"] for row in rows if not row.get("given_out", True))
        work.extend((place, profile, row) for row in rows if row.get("given_out", True))

    def run(item):
        place, profile, row = item
        target = dict(profile=profile, name=row["name"], handle=row["handle"])
        if row["state"] in (*compute_top.GONE, "new disk") or any(
            w["reason"] == "other_build" for w in row["warnings"]
        ):
            return dict(target, reason="lease_unavailable", state=row["state"], warnings=row["warnings"])
        try:
            auth = AuthManager(place, allow_direct_refresh=args.allow_direct_refresh)
            with (
                DotsBackendClient(auth, base_url=args.base_url) as backend,
                AsbClient(auth, asb_url=args.asb_url) as asb,
            ):
                result, _ = compute_calls.run(
                    Environments(place, backend, asb), row["handle"], args.argv, preserve_bytes=True
                )
            if result.pop("transport_failure", False):
                result["note"] = "Exit 255 can come from SSH or the remote command. Check the machine before retrying."
            return {**result, **target}
        except Exception as exc:  # One failed profile or machine must not hide the results from its neighbours.
            return dict(target, reason=getattr(exc, "code", type(exc).__name__), detail=compute_calls.scrub(exc))

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(run, work))
    left_out = {"left_out_spare": spare} if spare else {}
    return {"machines": results, "errors": errors, **left_out}, int(
        bool(errors) or any(r.get("exit_code") != 0 for r in results)
    )
