# SPDX-License-Identifier: 0BSD
"""CLI orchestration for machine-file allocations and existing leases."""

from pathlib import Path

from . import compute_spec, compute_spec_job
from .errors import ValidationError


def prepare(manager, args):
    if args.count is not None or args.continue_fleet or args.cancel_fleet or args.resume:
        raise ValidationError("Use up NAME --spec for a new lease, or compute apply NAME for an existing lease.")
    saved = compute_spec.load(manager.home, args.spec)
    actions = compute_spec.machine_actions()
    machine = saved["spec"].get("machine", {})
    explicit = getattr(args, "spec_explicit", set())
    overrides = {key: getattr(args, a.dest) for key, a in actions.items() if a.dest in explicit}
    for value in compute_spec.strings(overrides):
        compute_spec.safe(value)
    if "fallback" in overrides and actions["fallback"].dest == "no_fallback":
        overrides["fallback"] = not overrides["fallback"]
    for dest, value in compute_spec.machine_values(machine, actions).items():
        if dest not in explicit:
            setattr(args, dest, value)
    if path := args.tailscale_credential_file:
        if "tailscale_credential_file" not in explicit:
            path = str((Path(saved["source"]).parent / path).resolve())
        manager.tailscale_credential_file = path
        args.tailscale_credential_file = path
    saved["overrides"] = overrides
    args.machine_spec = saved


def table(report):
    rows = ["PART  STATE  SECONDS"]
    for r in report["parts"]:
        rows.append(f"{r['part']}  {r['state']}  {r['seconds']}" + ("  " + r["detail"] if r.get("detail") else ""))
    if report.get("detail"):
        rows.append(report["detail"])
    if report.get("next"):
        rows.append(report["next"])
    return "\n".join(rows)


def preview(args):
    report = dict(
        parts=[dict(part=n, state="skipped", seconds=0) for n in compute_spec_job.parts(args.machine_spec)],
        detail="New lease; guest proofs run after allocation.",
    )
    return report if args.as_json else table(report), 0


def converge(manager, handle, saved, *, only=None, dry=False, progress=None):
    from .compute_job import _compute_command

    names = compute_spec_job.parts(saved)
    if only and not any(only in (n, n.split(" ", 1)[0]) for n in names):
        raise ValidationError(f"Unknown part. Choose from {', '.join(names)}.")
    result, code = compute_spec_job.run(manager, handle, saved, only=only, dry=dry, progress=progress)
    if code:
        args = ["apply", handle]
        if only:
            args.extend(["--only", only])
        if dry:
            args.append("--dry-run")
        result["next"] = _compute_command(manager, *args)
    return result, code


def apply(manager, args):
    from .compute_draft import side_lock
    from .compute_fleet_look import running, change

    handle, _ = running(manager, args.handle)
    with side_lock(manager, handle, "machine-spec"):
        member = manager.record(handle)["compute"]
        prior = member.get("machine_spec")
        if args.spec:
            saved = compute_spec.load(manager.home, args.spec)
        elif prior and Path(prior["source"]).exists():
            saved = compute_spec.load(manager.home, prior["source"])
            if saved["sha256"] != prior["sha256"]:
                raise ValidationError(
                    "Machine file inputs changed. Review them and run compute apply NAME --spec FILE."
                )
        elif prior:
            saved = prior.copy()
        else:
            raise ValidationError("This lease has no machine file. Supply one with compute apply NAME --spec FILE.")
        saved["overrides"] = (prior or {}).get("overrides", {})
        # Allocation-only settings describe the original purchase. A later apply
        # cannot certify a different size, configuration or route on that lease.
        before = (
            compute_spec.recorded_options(member)
            | (prior or {}).get("spec", {}).get("machine", {})
            | saved["overrides"]
        )
        after = saved["spec"].get("machine", {}) | saved["overrides"]
        from .compute_admission import seconds

        for key in ("ttl", "keep"):
            for options in (before, after):
                if key in options:
                    value = options[key]
                    options[key] = "until-off" if value is True or value == "until-off" else seconds(value)
        if any(before.get(k) != v for k, v in after.items()):
            raise ValidationError("The file requests different allocation options. Use compute up NAME --spec FILE.")
        if args.only and not any(args.only in (n, n.split(" ", 1)[0]) for n in compute_spec_job.parts(saved)):
            raise ValidationError("Unknown part. Check the part names in compute spec show NAME.")
        if not args.dry_run and saved != prior:

            def remember(member):
                if prior and "machine_spec_created" not in member:
                    member["machine_spec_created"] = prior
                member["machine_spec"] = saved

            change(manager, handle, remember)
        result, code = converge(manager, handle, saved, only=args.only, dry=args.dry_run)
        return result if args.as_json else table(result), code
