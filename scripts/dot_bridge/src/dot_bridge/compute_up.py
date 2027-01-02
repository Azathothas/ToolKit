# SPDX-License-Identifier: 0BSD
"""Bring up one or several leases through the same admission and setup steps."""

import hashlib
import sys
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from contextvars import copy_context

from . import compute_job
from .compute_autostart import register
from .compute_errors import printable
from .errors import BridgeError, SignInMissing, ValidationError, require_sign_in
from .work_placement import manager_for


def start(manager, args, script):
    from .compute_admission import launch, prefix

    args.on_lease = lambda: register(
        manager.home, getattr(args, "announce", None) or args.progress, off=args.no_autostart
    )
    args.setup_digest = hashlib.sha256(script).hexdigest() if script else None
    report, code = launch(manager, args)
    if script and report.get("state") == "ready":
        args.progress(f"ready, checking setup for {args.setup_file.name}")

        show = None if args.as_json or args.more_names else compute_job._printer(sys.stderr.buffer)
        repeat = True  # The same command goes on with the same run, also after a break before its start.

        try:
            options = {"timeout": args.setup_timeout} if getattr(args, "setup_timeout", None) else {}
            done = compute_job.setup(manager, report["handle"], args.setup_file.name, script, show, **options)
            repeat = done.get("reason") == "start_unconfirmed" or "next_argv" not in done
        except KeyboardInterrupt:
            done = {
                "state": "unknown",
                "reason": "interrupted",
                "detail": "Setup was interrupted on this PC before its result was recorded.",
            }
            code = 130
        except BridgeError as exc:  # The machine is there. Its report must not get lost.
            done = {
                "state": "not_started" if exc.code in compute_job.SETUP_NOT_STARTED else "unknown",
                "reason": exc.code,
                "detail": f"{exc.code}: {exc}",
            }
        if show:
            show(b"", 0)
        if repeat and done.get("exit_code") != 0:
            words = ["up", "--resume", report["handle"], "--setup", str(args.setup_file.resolve())]
            if getattr(args, "setup_timeout", None):
                words += ["--setup-timeout", args.setup_timeout]
            line = compute_job._compute_command(manager, *words)
            done = {**done, "next_argv": [*prefix(manager), *words]}
            if done.get("reason") == "start_unconfirmed":
                done["detail"] = f"Start was unconfirmed. Recover this setup with {line}."
            if done.get("reason") == "job_runs":
                done["wait_argv"] = [*prefix(manager), "job", "wait", report["handle"], "setup"]
                done["detail"] = (
                    f"Another setup is still running. This script did not start. After that setup ends, run {line}."
                )
            action = (
                "run setup again" if "exit_code" in done or done["state"] == "not_started" else "recover this setup"
            )
            if done.get("reason") != "job_runs":
                args.progress(f"To {action}, run {line}")
        if done.get("exit_code") == 0 and done.get("detail"):
            args.progress(printable(done["detail"]))
        report["setup"] = done
        if done.get("exit_code") != 0:
            code = code or 1
            what = f"exit {done['exit_code']}" if "exit_code" in done else done.get("detail")
            args.progress(f"the machine is ready, but its setup did not end well: {printable(what)}")
    if report.get("state") == "ready" and not code:
        saved = getattr(args, "machine_spec", None)
        if getattr(args, "resume", None):
            saved = (manager.record(report["handle"]) or {}).get("compute", {}).get("machine_spec")
        if saved:
            from .compute_draft import side_lock
            from .compute_spec_apply import converge

            handle = report["handle"]
            with side_lock(manager, handle, "machine-spec"):
                current = (manager.record(handle) or {}).get("compute", {}).get("machine_spec")
                if current:
                    result, code = converge(manager, handle, current, progress=args.progress)
                    report["machine_spec"] = result
                else:
                    raise ValidationError("The lease lost its machine definition. Inspect it with compute status.")
    return report, code


def check_start(manager, args, *, sign_in=True):
    """Validate local options before asking for sign-in, enrollment or a forecast."""
    from . import compute_admission, compute_group, compute_session, direct_tailnet
    from .compute_checkpoint import paths
    from .compute_lifecycle import keep_request

    if args.keep is not None:
        keep_request(None if args.keep is True else args.keep)
    if args.count is None:
        given = [name for name in (args.lease_name, args.name) if name is not None]
        if given:
            compute_session.lease_name(*given)
        for name in args.more_names:
            compute_session.lease_name(name)
        compute_group.asked(manager.home, args.group)
    compute_admission.validate_options(args, None)
    compute_admission.selection(manager, args.config_name)
    compute_admission.seconds(args.ttl)
    paths(args.output or ["outputs"])
    direct_tailnet.asked(manager.home, args.direct_tailnet, args.net)
    if sign_in:
        require_sign_in(manager.backend, manager.home)


def command(manager, args):
    try:
        return _command(manager, args)
    except SignInMissing as exc:
        from .compute_lifecycle import result

        if not args.as_json:
            print(str(exc), file=sys.stderr)
            return None, 1
        if args.count is not None:
            report = dict(
                schema="compute-fleet/1", wanted=args.count, machines=[], given_out=[], state="refused", reason=exc.code
            )
        else:
            report = result(manager.home, state="refused", reason=exc.code)
        report.update(detail=str(exc), next_argv=exc.details["next_argv"], error_class="local_precondition")
        if args.more_names:
            report["machines"] = [
                dict(name=name, state="refused", reason=exc.code, exit_code=1, detail=str(exc))
                for name in [args.lease_name, *args.more_names]
            ]
        return report, 1


def _command(manager, args):
    if getattr(args, "spec", None):
        from .compute_spec_apply import prepare, preview

        prepare(manager, args)
        if args.dry_run:
            check_start(manager, args, sign_in=False)
            if args.setup_file:
                compute_job.setup_script(args.setup_file)
            if args.setup_timeout:
                if not args.setup_file:
                    raise ValidationError("Supply --setup FILE with --setup-timeout.")
                compute_job.seconds_of(args.setup_timeout)
            return preview(args)
    elif getattr(args, "dry_run", False):
        raise ValidationError("Supply a machine file with --spec FILE to preview the parts.")
    if getattr(args, "setup_timeout", None) is not None:
        if not args.setup_file or args.continue_fleet or args.cancel_fleet:
            raise ValidationError("--setup-timeout needs --setup FILE on a new start or a lease resume.")
        compute_job.seconds_of(args.setup_timeout)
    if args.count is not None or args.continue_fleet or args.cancel_fleet:
        from .compute_fleet import command as fleet_command

        return fleet_command(manager, args)
    if alone := [
        flag for flag in ("over", "cpu", "tools", "probe_url", "download_url") if getattr(args, flag, None) is not None
    ]:
        raise ValidationError(f"--{alone[0].replace('_', '-')} belongs to compute up --count, --continue or --cancel.")
    script = compute_job.setup_script(args.setup_file) if args.setup_file else None
    names = [args.lease_name, *args.more_names]
    if args.more_names and (args.resume or args.name or args.config_name):
        raise ValidationError(
            "For several new leases, supply positional names and leave out --resume, --name and --compute-configuration."
        )
    if len(names) != len(set(names)):
        raise ValidationError("Each requested lease needs a distinct name.")

    if not args.resume:
        check_start(manager, args)
    if not args.more_names:
        args.progress = lambda text: print(f"dot_bridge compute up: {text}", file=sys.stderr, flush=True)
        if getattr(args, "usable", False):
            from .compute_early import detached

            report, code = detached(manager, args, script)
        else:
            report, code = start(manager, args, script)
        if not args.as_json and report.get("state") == "usable":
            from .compute_copy import command_text

            print(f"USABLE {report['handle']} | {command_text(report['ssh_argv'])} | checks go on", flush=True)
            return None, code
        if not args.as_json and report.get("state") == "ready":
            from .compute_admission import ready_line

            print(ready_line(report), flush=True)
            if result := report.get("machine_spec"):
                from .compute_spec_apply import table

                print(table(result))
            report = None
        return report, code

    def one(name):
        member = copy(args)
        member.lease_name = name
        member.progress = lambda text: print(
            f"dot_bridge compute up {printable(name)}: {text}", file=sys.stderr, flush=True
        )
        try:
            with manager_for(manager.home, member) as target:
                if hasattr(manager, "tailscale_credential_file"):
                    target.tailscale_credential_file = manager.tailscale_credential_file
                if getattr(member, "usable", False):
                    from .compute_early import detached

                    report, code = detached(target, member, script)
                else:
                    report, code = start(target, member, script)
            return dict(report, name=name, exit_code=code)
        except Exception as exc:
            from .compute_calls import scrub

            return dict(
                name=name,
                state="refused",
                reason=getattr(exc, "code", type(exc).__name__),
                detail=scrub(exc),
                exit_code=1,
            )

    # Before anything starts. A missing configuration takes minutes, so more names go on side by side then.
    from .compute_configurations import BUILDS_AT_ONCE, forecast

    if line := forecast(manager, len(names), adding=args.add_configuration):
        print(f"dot_bridge compute up: {line}", file=sys.stderr, flush=True)
    with ThreadPoolExecutor(max_workers=BUILDS_AT_ONCE if args.add_configuration else 4) as pool:
        futures = [pool.submit(copy_context().run, one, name) for name in names]
        reports = [future.result() for future in futures]
    return {"machines": reports}, int(any(row["exit_code"] for row in reports))
