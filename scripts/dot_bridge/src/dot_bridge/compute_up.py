# SPDX-License-Identifier: 0BSD
"""Bring up one or several leases through the same admission and setup steps."""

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
    from .compute_admission import launch

    args.on_lease = lambda: register(
        manager.home, getattr(args, "announce", None) or args.progress, off=args.no_autostart
    )
    report, code = launch(manager, args)
    if script and report.get("state") == "ready":
        args.progress(f"ready, now {args.setup_file.name} runs as the job setup")

        show = None if args.as_json or args.more_names else compute_job._printer(sys.stderr.buffer)

        try:
            done = compute_job.setup(manager, report["handle"], args.setup_file.name, script, show)
        except KeyboardInterrupt:
            done = {
                "state": "unknown",
                "reason": "interrupted",
                "detail": "Setup was interrupted on this PC. Check the job on the machine.",
                "next_argv": ["dot_bridge", "compute", "job", "wait", report["handle"], "setup"],
            }
            code = 130
        except BridgeError as exc:  # The machine is there. Its report must not get lost.
            done = {
                "state": "not_started" if exc.code == "job_runs" else "unknown",
                "reason": exc.code,
                "detail": f"{exc.code}: {exc}",
                "next_argv": ["dot_bridge", "compute", "job", "wait", report["handle"], "setup"],
            }
        if show:
            show(b"", 0)
        report["setup"] = done
        if done.get("exit_code") != 0:
            code = code or 1
            what = f"exit {done['exit_code']}" if "exit_code" in done else done.get("detail")
            args.progress(f"the machine is ready, but its setup did not end well: {printable(what)}")
    return report, code


def command(manager, args):
    if not (args.resume or args.continue_fleet or args.cancel_fleet):
        try:
            require_sign_in(manager.backend, manager.home)
        except SignInMissing as exc:
            from .compute_lifecycle import result

            if not args.as_json:
                return str(exc), 1
            report = result(manager.home, state="refused", reason=exc.code)
            report.update(detail=str(exc), next_argv=exc.details["next_argv"], error_class="local_precondition")
            return report, 1
    if args.count is not None or args.continue_fleet or args.cancel_fleet:
        from .compute_fleet import command as fleet_command

        return fleet_command(manager, args)
    if alone := [flag for flag in ("over", "cpu", "tools") if getattr(args, flag) is not None]:
        raise ValidationError(f"--{alone[0]} belongs to compute up --count, --continue or --cancel.")
    script = compute_job.setup_script(args.setup_file) if args.setup_file else None
    if not args.more_names:
        args.progress = lambda text: print(f"dot_bridge compute up: {text}", file=sys.stderr, flush=True)
        report, code = start(manager, args, script)
        if not args.as_json and report.get("state") == "ready":
            from .compute_admission import ready_line

            print(ready_line(report), flush=True)
            report = None
        return report, code

    names = [args.lease_name, *args.more_names]
    if args.resume or args.name or args.config_name:
        raise ValidationError(
            "For several new leases, supply positional names and leave out --resume, --name and --compute-configuration."
        )
    if len(names) != len(set(names)):
        raise ValidationError("Each requested lease needs a distinct name.")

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
