"""Read and reconcile one profile-owned draft at a time."""

import argparse
import hashlib
import math
import re
import sys
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from filelock import Timeout

from .compute_draft import check_row, field, local, operation, proof, require, undispatched
from .compute_errors import NO_ACTIVE_RECORD, classify_failure
from .env_access import _HANDLE, RECHECK_S
from .errors import BridgeError, redact_text
from .install_mcp import launcher_command

CLOCK_CHECK_SCOPE = (
    "Checks for clock jumps and known skew. A missing or stale offset sample leaves clock accuracy unverified."
)


class RenewalPrecondition(BridgeError):
    """A local deadline guard prevented renewal."""


def result(home, worker=None, *, state="observed", reason="lease_observed"):
    prefix = [launcher_command(), "--codex-home", str(home.resolve()), "compute"]
    return {
        "schema": "compute/1",
        "state": state,
        "reason": reason,
        "profile": str(home.resolve()),
        "handle": worker,
        "class": None,
        "backend": None,
        "route_requested": None,
        "route_chosen": None,
        "route_reason": None,
        "routes": {},
        "checks": {},
        "core_checks": {},
        "tool_checks": {},
        "allocated_at": None,
        "requested_expires_at": None,
        "service_expires_at": None,
        "expires_at": None,
        "remaining_seconds": None,
        "short_grant": None,
        "timer": None,
        "checkpoint": None,
        "worker": None,
        "retry_after_s": None,
        "ssh_argv": None,
        "attach_argv": None,
        "recovery_argv": None,
        "worker_action_argv": None,
        "next_argv": prefix + ["ls"],
    }


def input_failure(argv, exc):
    from .profiles import resolve_profile

    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    for flag in ("--codex-home", "--profile", "--config"):
        parser.add_argument(flag)
    try:
        args, _ = parser.parse_known_args(argv)
        ctx = resolve_profile(
            codex_home=args.codex_home, profile=args.profile, config_path=args.config, require_existing_codex_home=False
        )
        out = result(ctx.codex_home, state="refused", reason=exc.code)
    except (argparse.ArgumentError, BridgeError, OSError, ValueError):
        out = result(Path.cwd(), state="refused", reason=exc.code)
        out.update(profile=None, next_argv=[launcher_command(), "compute", "--help"])
    out.update(
        error=redact_text(str(exc)),
        detail=redact_text(str(exc)),
        error_class=classify_failure(exc).value,
        **{
            key: exc.details[key]
            for key in ("argument", "expected", "pre_admission", "rejected_value")
            if key in exc.details
        },
    )
    return out


def timestamp(value):
    try:
        if isinstance(value, str):
            date = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if date.tzinfo is not None:
                return date.timestamp()
        if isinstance(value, dict):
            seconds = value.get("seconds")
            nanos = value.get("nanos", 0)
            if re.fullmatch(r"-?[0-9]{1,12}", str(seconds)) and type(nanos) is int and 0 <= nanos < 10**9:
                return int(seconds) + nanos / 10**9
    except (ValueError, OverflowError, OSError):
        pass
    raise BridgeError("Invalid service lease deadline.", code="environment_unverified")


def utc(seconds):
    return datetime.fromtimestamp(seconds, UTC).isoformat().replace("+00:00", "Z")


def lifetime(allocated, ttl, grant, now):
    require(type(allocated) in (float, int) and math.isfinite(allocated), "Invalid allocation time.")
    require(type(ttl) is int and ttl > 0, "Invalid compute lifetime.")
    requested = allocated + ttl
    effective = min(requested, grant)
    try:
        return dict(
            allocated_at=utc(allocated),
            requested_expires_at=utc(requested),
            service_expires_at=utc(grant),
            expires_at=utc(effective),
            remaining_seconds=max(0, math.floor(effective - now)),
            short_grant=grant < requested,
        )
    except (ValueError, OverflowError, OSError) as exc:
        raise BridgeError("Invalid lease deadline.", code="environment_unverified") from exc


def grant_deadline(manager, row):
    env = row["environment_id"]
    reply = manager.asb.unary("EnvironmentService/ReadEnvironmentSpec", {"environment_id": env}, timeout=20)
    spec = field(reply, "spec")
    # The request names the environment. The reply carries no environment id in the sampled responses
    # (MEASURED 2026-12-18); if one is present it must match. A draft's spec names its own source config and
    # version ids (another id space), so the binding is the installed recipe, which must be present.
    require(field(spec, "environment_id", env) == env, "Lease changed.")
    script = field(spec, "install_script")
    require(
        isinstance(script, str)
        and hashlib.sha256(script.encode()).hexdigest() == row["compute"]["publication"]["recipe"],
        "Lease configuration changed.",
    )
    return timestamp(field(spec, "lease_expires_at"))


def checkpoint_margin(row):
    receipt = row["compute"].get("checkpoint") or {}
    return max(60, 2 * receipt.get("duration_seconds", 0))


def renewal_due(row, grant, now):
    member = row["compute"]
    requested = row["create_at"] + member["ttl_seconds"]
    lead = max(1800, checkpoint_margin(row)) if "guest_options" in member else 600
    previous = member.get("renewal", {})
    retry_window = 60 if "guest_options" not in member else min(60, (grant - previous.get("attempt_at", now)) / 2)
    just_attempted = grant in (previous.get("observed_grant"), previous.get("verified_grant")) and (
        previous.get("dispatched", True) and 0 <= now - previous.get("attempt_at", 0) < retry_window
    )
    return grant < requested and 0 < grant - now <= lead and not just_attempted


def renew_if_due(manager, worker, row, grant, now):
    """Renew a short service grant only within the user's requested lifetime."""
    member = row["compute"]
    if not renewal_due(row, grant, now):
        return grant
    from .compute_admission import authority_check

    previous = member.get("renewal", {})
    if previous.get("dispatched") and previous.get("observed_grant") == grant and "verified_grant" not in previous:
        with authority_check(manager, worker, row):
            observed = grant_deadline(manager, row)
        if observed != grant:
            return observed
    return resume_grant(manager, worker, row, grant, now)


def resume_grant(manager, worker, row, grant, now, *, before_dispatch=None):
    from .compute_admission import FAILURES, authority_check

    member = row["compute"]
    attempt = dict(attempt_at=now, observed_grant=grant, dispatched=False)
    try:
        with authority_check(manager, worker, row):
            proof(manager, worker, row, running=True)
        local(manager, worker, row)
        if before_dispatch is not None:
            before_dispatch()
        attempt["dispatched"] = True
        member["renewal"] = attempt
        manager._store(worker, row)
        with authority_check(manager, worker, row):
            manager.asb.unary(
                "EnvironmentService/ResumeManagedEnvironment", {"environment_id": row["environment_id"]}, timeout=20
            )
            observed = grant_deadline(manager, row)
    except FAILURES as exc:
        local(manager, worker, row)
        member["renewal"] = {**attempt, "failure_type": type(exc).__name__}
        manager._store(worker, row)
        raise
    local(manager, worker, row)
    member["renewal"]["verified_grant"] = observed
    manager._store(worker, row)
    return observed


def compute_extend(manager, lease, ttl):
    """Request at least ttl from this call. Return the compute/1 report and CLI exit code."""
    from .cloud_worker_env import require_compute_config
    from .compute_admission import CLOCK_SKEW_S, AdmissionEvidence, authority_check, seconds
    from .compute_errors import stderr_detail
    from .compute_session import resolve_handle
    from .runtime_env import server_clock_offset

    out = result(manager.home)
    started = time.time()
    start_tick = time.monotonic()
    try:
        duration = seconds(ttl)
        worker = resolve_handle(manager, lease)
        out["handle"] = worker
        with operation(manager, worker):
            row = manager.record(worker)
            if row is None:
                out.update(
                    state="refused",
                    reason=NO_ACTIVE_RECORD,
                    detail="No active compute lease.",
                    error_class="definitive_refusal",
                    clock_check_scope=CLOCK_CHECK_SCOPE,
                )
                return out, 1
            member = local(manager, worker, row)
            require(row.get("state") == "running" and not member.get("replaced"), "Lease is retired or replaced.")
            require_compute_config((member.get("publication") or {}).get("name"))
            allocated = row.get("create_at")
            require(isinstance(allocated, (float, int)) and "ttl_seconds" in member, "Missing allocation lifetime.")
            old_end = allocated + member["ttl_seconds"]
            # The journal stores integer seconds from allocation. Round up by less than one second.
            requested_ttl = max(member["ttl_seconds"], math.ceil(started - allocated + duration))
            target = allocated + requested_ttl
            utc(target)  # Validate the requested timestamp before dispatch.

            def check_time(grant):
                now = time.time()
                if not (
                    abs(server_clock_offset()) < CLOCK_SKEW_S
                    and now >= allocated
                    and abs(now - started - (time.monotonic() - start_tick)) < CLOCK_SKEW_S
                ):
                    raise RenewalPrecondition(
                        "PC clock skew prevents verifying lease expiry. Synchronize the clock and retry.",
                        code="clock_skew",
                    )
                if now >= min(old_end, grant):
                    raise RenewalPrecondition("Compute lease has expired.", code="lease_expired")

            check_time(old_end)
            guest_note = None
            evidence = AdmissionEvidence.read(manager, worker, row) if member.get("ssh") else None
            if evidence is not None and evidence.failure is not None:
                from .compute_draft import guest_unreachable

                if not guest_unreachable(evidence.failure):
                    evidence.apply(manager, worker, row)
                    raise evidence.failure
                # Renewal is a service grant; an unreachable guest supervisor must not block it (CMP-23).
                guest_note = "Guest unreachable; renewed the service lease only. " + (
                    stderr_detail(str(evidence.failure)) or type(evidence.failure).__name__
                )
                evidence = None
            if evidence is not None:
                grant = evidence.grant
            else:
                with authority_check(manager, worker, row):
                    proof(manager, worker, row, running=True)
                    grant = grant_deadline(manager, row)
                evidence = AdmissionEvidence.partial(member, grant)
            # Honor a shorter observed grant immediately, even if the local clock later blocks renewal.
            if member.get("grant") is None or grant < member["grant"]:
                AdmissionEvidence.partial(member, grant).apply(manager, worker, row)

            def confirm_observation():
                check_time(grant)
                evidence.apply(manager, worker, row)

            if grant < target:
                check_time(grant)
                grant = resume_grant(manager, worker, row, grant, started, before_dispatch=confirm_observation)
            else:
                confirm_observation()
            AdmissionEvidence.partial(member, grant).apply(manager, worker, row, renew_grant=True)
            check_time(grant)
            member["ttl_seconds"] = requested_ttl
            manager._store(worker, row)
            out = projection(manager.home, worker, row)
            out["clock_check_scope"] = CLOCK_CHECK_SCOPE
            if guest_note:
                out["guest"] = guest_note[:400]
            if out["short_grant"]:
                detail = "The verified service grant ends before the requested deadline. Checkpoint before expiry."
                out.update(
                    state="degraded",
                    reason="short_grant",
                    detail=detail,
                    error=detail,
                    code="short_grant",
                    error_code="short_grant",
                    next_argv=out["next_argv"][:-2] + ["checkpoint", worker],
                )
                return out, 1
            out.update(reason="lease_extended")
            return out, 0
    except Exception as exc:
        out.update(
            state="refused",
            reason=getattr(exc, "code", type(exc).__name__),
            detail=stderr_detail(str(exc)) or type(exc).__name__,
            error_class="local_precondition" if isinstance(exc, RenewalPrecondition) else classify_failure(exc).value,
            clock_check_scope=CLOCK_CHECK_SCOPE,
        )
        return out, 1


def expiry_warning(row, deadline, now):
    lead = 1800 if "guest_options" in row["compute"] else 600
    if 0 < deadline - now <= lead:
        return f"Compute lease ends at {utc(deadline)}. Save declared outputs now."
    return None


@contextmanager
def warn_during_command(manager, worker):
    """Observe journal changes while the foreground command owns stderr."""
    stop = threading.Event()
    last = None

    def check():
        nonlocal last
        try:
            row = manager.record(worker)
            if row and row.get("state") == "running":
                member = row["compute"]
                deadline = min(member["grant"], row["create_at"] + member["ttl_seconds"])
                warning = expiry_warning(row, deadline, time.time())
                if warning and deadline != last:
                    print(warning, file=sys.stderr, flush=True)
                    last = deadline
        except (BridgeError, KeyError, OSError, TypeError, ValueError):
            pass  # Best-effort diagnostics must preserve the command's I/O and exit status.

    def watch():
        while not stop.wait(5):
            check()

    check()
    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        yield
    finally:
        stop.set()
        watcher.join()


def warn_guest(manager, worker, row, grant, clock):
    """Deliver each threshold once per grant, retrying failures on the next tick."""
    from .compute_admission import FAILURES, authority_check
    from .compute_guest import direct

    member = row["compute"]
    deadline = min(grant, row["create_at"] + member["ttl_seconds"])
    for minutes in (30, 5):
        now = clock()
        if not member.get("uml_identity") or not 0 < deadline - now <= minutes * 60:
            continue
        key = str(minutes)
        previous = member.get("deadline_warnings", {}).get(key, {})
        if previous.get("deadline") == deadline and previous.get("delivered"):
            continue
        message = f"Compute lease ends at {utc(deadline)} (T-{minutes}m warning). Save declared outputs now."
        try:
            with authority_check(manager, worker, row):
                reply = direct(manager, row, ["sudo", "-n", "wall", message], timeout_ms=10000)
            delivered = reply.get("exit_code") == 0
        except FAILURES:
            delivered = False
        local(manager, worker, row)
        member.setdefault("deadline_warnings", {})[key] = dict(deadline=deadline, at=now, delivered=delivered)
        if delivered:
            member["warned_deadline"] = deadline
        manager._store(worker, row)


def guest_deadline(manager, worker, row, grant, clock):
    from .compute_admission import FAILURES, unavailable

    try:
        grant = renew_if_due(manager, worker, row, grant, clock())
    except FAILURES as exc:
        # Reserve the final seconds for retrying the ownership proof.
        if unavailable(exc) and grant - clock() > RECHECK_S + 20:
            warn_guest(manager, worker, row, grant, clock)
        raise
    warn_guest(manager, worker, row, grant, clock)
    return grant


def busy_tick(manager, worker, row):
    """Record a timer tick whose guest work could not finish because the guest or its route was busy (CMP-40).

    The proof is kept (the failure was transient). The tick keeps the timer visibly live and makes the next attempt
    wait RECHECK_S, instead of asking a saturated guest again at once while holding the lease lock. It never
    replaces the failure being reported."""
    try:
        local(manager, worker, row)
        now = time.time()
        row["compute"]["timer"] = dict(last_tick=now, next_due=now + RECHECK_S)
        manager._store(worker, row)
    except (BridgeError, OSError, ValueError, Timeout):
        pass


def maintain(manager, worker, row, *, now=None):
    """Run under this lease's operation lock after fresh ownership checks."""
    from .compute_checkpoint import copy_outputs

    clock_override = now
    now = time.time() if now is None else now
    member = row["compute"]
    from .compute_admission import FAILURES, AdmissionEvidence, record_failure

    clock = time.time if clock_override is None else lambda: clock_override
    cached = member.get("grant") if "guest_options" in member else None
    urgent = cached is not None and renewal_due(row, cached, clock())
    try:
        grant = guest_deadline(manager, worker, row, cached, clock) if urgent else grant_deadline(manager, row)
    except FAILURES as exc:
        # A definitive refusal of the lease invalidates the last proof; an outage (typed or transport) keeps it.
        record_failure(manager, worker, row, exc)
        from .compute_admission import unavailable

        if not urgent and "guest_options" in member and member.get("grant") and unavailable(exc):
            warn_guest(manager, worker, row, member["grant"], time.time if clock_override is None else lambda: now)
        raise
    local(manager, worker, row)
    if "guest_options" in member:
        if not urgent:
            grant = guest_deadline(manager, worker, row, grant, clock)
        now = clock()
    if "admission" in member:
        initial_deadline = min(grant, row["create_at"] + member["ttl_seconds"])
        proof_wall = (member.get("proof") or {}).get("wall", 0)
        if (
            now < initial_deadline
            and (member["admission"] == "admitted" or member.get("guest_repair_pending"))
            and not member.get("replaced")
            and now - proof_wall >= 120
        ):
            if "guest_options" in member and member.get("uml_identity") and not member.get("guest_stopped"):
                from . import compute_guest, compute_session
                from .compute_admission import admit

                # Authenticate the allocation independently of the supervisor before asking it to repair.
                try:
                    proof(manager, worker, row, running=True)
                    observed = compute_guest.seen(manager, worker, row, "up")
                    listener = member.get("ssh") or {}
                    if member.get("guest_repair_pending") or any(
                        observed.get(k) != listener.get(k) for k in ("pid", "birth", "port")
                    ):
                        member["guest_repair_pending"] = True
                        manager._store(worker, row)
                        if admit(manager, worker, row):
                            member.pop("guest_repair_pending", None)
                            member["recovery_certifying"] = True
                            manager._store(worker, row)
                    else:
                        compute_session.start_portal(manager, worker, row)
                except FAILURES as exc:
                    from .compute_admission import unavailable

                    if member.get("guest_repair_pending") and not unavailable(exc):
                        local(manager, worker, row)
                        member.pop("guest_repair_pending")
                        manager._store(worker, row)
                    record_failure(manager, worker, row, exc)
                    if unavailable(exc):
                        busy_tick(manager, worker, row)
                    raise
            evidence = AdmissionEvidence.read(manager, worker, row)
            grant = evidence.apply(manager, worker, row, grant_cap=grant)
        elif grant != member.get("grant"):
            AdmissionEvidence.partial(member, grant).apply(manager, worker, row, renew_grant=True)
    deadline = grant
    if "ttl_seconds" in member:
        deadline = min(grant, row["create_at"] + member["ttl_seconds"])
    local(manager, worker, row)
    now = time.time() if clock_override is None else clock_override
    if now >= deadline:
        row["state"] = "cleanup_pending"
        manager._store(worker, row)
        manager._stop(worker, row)
        return True
    previous = (member.get("checkpoint") or {}).get("verified_at", 0)
    due = min(previous + 300, deadline - checkpoint_margin(row))
    if member.get("replaced"):
        member["timer"] = dict(last_tick=now, next_due=min(deadline, now + RECHECK_S))
        manager._store(worker, row)
        return False
    if due <= now and (previous < deadline - checkpoint_margin(row) or previous + 300 <= now):
        try:
            checkpoint = copy_outputs(manager, worker, row)
        except FAILURES as exc:
            if "admission" in member and getattr(exc, "admission_recorded_for", None) != worker:
                record_failure(manager, worker, row, exc)
            from .compute_admission import unavailable

            if unavailable(exc):
                busy_tick(manager, worker, row)
            raise
    else:
        checkpoint = member.get("checkpoint")
    if checkpoint:
        member["checkpoint"] = checkpoint
        manager._store(worker, row)
    tick = time.time()
    next_copy = checkpoint["verified_at"] + 300 if checkpoint else tick
    margin_at = deadline - checkpoint_margin(row)
    next_due = min(deadline, next_copy, tick + RECHECK_S)
    if checkpoint and checkpoint["verified_at"] < margin_at:
        next_due = min(next_due, margin_at)
    member["timer"] = dict(last_tick=tick, next_due=next_due)
    manager._store(worker, row)
    if member.pop("recovery_certifying", False):
        from .compute_admission import commit

        manager._store(worker, row)
        commit(manager, worker, row)
    return False


def reap_running(manager, worker, *, dry_run):
    """Check the original grant under the handle lock before requesting retirement."""
    from .compute_admission import authority_check, shorten_grant

    with operation(manager, worker):
        row = manager.record(worker)
        if row is None:
            return False
        check_row(manager, worker, row)
        if row.get("state") != "running":
            return row.get("state") == "cleanup_pending" or undispatched(row)
        if not row["compute"].get("checkpoint_required"):
            return False
        with authority_check(manager, worker, row):
            _, status = proof(manager, worker, row)
            if status.get("phase") == "deleted":
                if not dry_run:
                    row["state"] = "cleanup_pending"
                    manager._store(worker, row)
                return True
            deadline = grant_deadline(manager, row)
        if "admission" in row["compute"]:
            deadline = shorten_grant(manager, worker, row, deadline)
        if "ttl_seconds" in row["compute"]:
            deadline = min(deadline, row["create_at"] + row["compute"]["ttl_seconds"])
        local(manager, worker, row)
        if time.time() < deadline:
            return False
        if not dry_run:
            row["state"] = "cleanup_pending"
            manager._store(worker, row)
        return True


def projection(home, worker, row):
    from .slot_holders import holder, lease_holds_slot

    out = result(home, worker)
    if row["compute"].get("reservation") and lease_holds_slot(home, worker, row):
        out["holder"] = holder(home, worker, "draft")
    out.update({"class": "dot_draft", "backend": "cloud", "observed_at": utc(time.time())})
    prefix = out["next_argv"][:-1]
    member = row["compute"]
    if "guest_options" in member:
        out["execution_target"] = "uml"
        out["guest_name"] = (member.get("uml_identity") or {}).get("name")
        out["guest_network"] = member.get("guest_net")
        out["guest_engine"] = member.get("guest_engine")
        if out["guest_engine"] in {"smp", "one", "qemu"}:
            out["engine_fallback"] = {"preferred": "inproc", "selected": out["guest_engine"]}
        for name in ("host_setup", "host_route"):
            if name in member:
                out[name] = member[name]
    if "ttl_seconds" in member and isinstance(member.get("grant"), (int, float)):
        deadline = min(member["grant"], row["create_at"] + member["ttl_seconds"])
        if "deadline_warnings" in member:
            out["deadline_warnings"] = member["deadline_warnings"]
        now = time.time()
        out.update(lifetime(row["create_at"], member["ttl_seconds"], member["grant"], now))
        if warning := expiry_warning(row, deadline, now):
            out["warning"] = warning
    out["checkpoint"] = member.get("checkpoint")
    if (
        row["compute"].get("replaced")
        and row["compute"].get("checkpoint_required")
        and not row["compute"].get("final_copy")
    ):
        out["output_obligation"] = "unrecovered_output"
    timer = row["compute"].get("timer")
    if isinstance(timer, dict) and type(timer.get("last_tick")) in (int, float):
        out["timer"] = {**timer, "live": 0 <= time.time() - timer["last_tick"] <= RECHECK_S * 2}
    pending = row.get("state") == "cleanup_pending"
    if pending:
        out.update(state="pending", reason="cleanup_pending", recovery_argv=prefix + ["reap", worker])
    out["next_argv"] = out["recovery_argv"] or prefix + ["status", worker]
    return out


def status_observation(manager, worker, row):
    from . import compute_session
    from .compute_admission import (
        FAILURES,
        AdmissionEvidence,
        observation_failure,
    )

    member = row["compute"]
    failures = []
    grant = None
    try:
        proof(manager, worker, row, running=True)
    except FAILURES as exc:
        failures.append(exc)
    else:
        try:
            grant = grant_deadline(manager, row)
        except FAILURES as exc:
            failures.append(exc)
        if member.get("ssh"):
            try:
                compute_session.same_machine(member, compute_session.identity(manager, row))
            except FAILURES as exc:
                failures.append(exc)
    failure = observation_failure(failures)
    evidence = AdmissionEvidence.partial(member, grant, failure)
    current, _ = evidence.commit_read(manager, worker, row)
    if failure and not current["compute"].get("replaced"):
        raise failure
    return current


def admission_status(manager, worker, row):
    from .compute_admission import derive
    from .compute_host import observe_processes

    out = derive(manager, worker, status_observation(manager, worker, row))
    observe_processes(manager, row, out)
    return out


LEASE_BUSY_RETRY_S = 15


def command(manager, action, worker, *, dry_run=False, visible=None):
    from .compute_session import GUEST_NAME, SUFFIX, resolve_handle, valid_alias

    if isinstance(worker, str) and (
        GUEST_NAME.fullmatch(worker.removesuffix(SUFFIX)) or valid_alias(worker.removesuffix(SUFFIX))
    ):
        try:
            worker = resolve_handle(manager, worker)
        except BridgeError as exc:
            out = result(manager.home, state="refused", reason=exc.code)
            out.update(error_class=classify_failure(exc).value, detail=redact_text(str(exc))[:400])
            return out, 1
    if action == "reap" and worker is None:
        out = result(manager.home)
        errors = {}
        try:
            rows = manager.records(errors=errors)
        except BridgeError as exc:
            out.update(
                state="refused",
                reason=exc.code,
                detail=redact_text(str(exc))[:400],
                error_class=classify_failure(exc).value,
            )
            return out, 1
        if visible is not None:
            errors = {k: v for k, v in errors.items() if not k.startswith("lease ") or k[6:] in visible}
        items = []
        for handle, row in rows.items():
            if visible is not None and handle not in visible:
                continue
            if isinstance(row.get("compute"), dict) and (
                row.get("state") == "cleanup_pending" or undispatched(row) or row["compute"].get("checkpoint_required")
            ):
                items.append(command(manager, action, handle, dry_run=dry_run))
        out.update(results=[item for item, _ in items], errors=errors)
        failed = any(code for _, code in items) or bool(errors)
        if failed:
            out.update(state="pending", reason="reap_incomplete")
            out["next_argv"] = next((item["next_argv"] for item, code in items if code), out["next_argv"])
        return out, int(failed)
    if not isinstance(worker, str) or not _HANDLE.fullmatch(worker):
        out = result(manager.home, state="refused", reason="invalid_handle")
        out.update(error_class="definitive_refusal", detail="Use a compute handle or an existing guest alias.")
        return out, 2
    out = result(manager.home, worker)
    row = None
    try:
        row = manager.record(worker)
        if row is None:
            state = {"status": "observed", "checkpoint": "refused"}.get(action, "released")
            out.update(state=state, reason=NO_ACTIVE_RECORD)
            return out, int(action == "checkpoint")
        check_row(manager, worker, row)
        out = projection(manager.home, worker, row)
        if action in ("checkpoint", "down"):
            with warn_during_command(manager, worker), operation(manager, worker):
                row = manager.record(worker)
                if row is None:
                    out.update(state="refused" if action == "checkpoint" else "released", reason=NO_ACTIVE_RECORD)
                    return out, int(action == "checkpoint")
                check_row(manager, worker, row)
                if action == "checkpoint":
                    from .compute_checkpoint import copy_outputs

                    require(row.get("state") == "running", "Checkpoint requires a running draft.")
                    copy = copy_outputs(manager, worker, row)
                    row["compute"].update(checkpoint=copy, checkpoint_required=True)
                    manager._store(worker, row)
                    out.update(checkpoint=copy, reason="checkpoint_verified")
                    return out, 0
                if row.get("state") == "running":
                    local(manager, worker, row)
                    if "admission" not in row["compute"]:
                        row["compute"]["checkpoint_required"] = True
                    row["state"] = "cleanup_pending"
                    manager._store(worker, row)
                out = projection(manager.home, worker, row)
                retired = manager._stop(worker, row)
                out = result(manager.home, worker, state="released", reason="lease_reconciled")
                out["checkpoint"] = row["compute"].get("checkpoint")
                out["retirement"] = {"phase": retired.get("phase"), "lease_absent": manager.record(worker) is None}
                if retired.get("incomplete_copy"):
                    out["retirement"]["incomplete_copy"] = retired["incomplete_copy"]
                return out, 0
        if action == "reap":
            if row.get("state") != "cleanup_pending" and not undispatched(row):
                if not reap_running(manager, worker, dry_run=dry_run):
                    return out, 0
                out.update(state="pending", recovery_argv=out["next_argv"][:-2] + ["reap", worker])
                out["next_argv"] = out["recovery_argv"]
            if dry_run:
                out["reason"] = "would_recheck"
                return out, 0
            receipt = manager.gc(recheck=worker, compute_only=True)
            if worker in receipt.get("absent", ()):
                return result(manager.home, worker, state="released", reason=NO_ACTIVE_RECORD), 0
            if worker in receipt.get("released", ()) and manager.record(worker) is None:
                return result(manager.home, worker, state="released", reason="lease_reconciled"), 0
            out.update(state="pending", reason="cleanup_pending")
            return out, 1
        if row.get("state") != "running":
            if (
                out["state"] == "pending"
                and row["compute"].get("checkpoint_required")
                and not row["compute"].get("final_copy")
            ):
                from .compute_draft import retirement_proof

                with operation(manager, worker):
                    current = manager.record(worker)
                    if current != row:
                        from .compute_draft import LeaseRowChanged

                        raise LeaseRowChanged("Compute lease changed.", code="environment_unverified")
                    _, status = retirement_proof(manager, worker, current)
                if status.get("phase") == "deleted":
                    out["reason"] = "unrecovered_output"
            return out, int(out["state"] == "pending")
        if row["compute"].get("replaced"):
            # A recorded replacement is projected as is, before any authority read, on every repeat.
            from .compute_admission import derive

            out = derive(manager, worker, row)
            return out, 1
        if row["compute"].get("admission") in ("admitted", "certifying", "incomplete"):
            out = admission_status(manager, worker, row)
            return out, int(out["state"] != "ready")
        if "admission" in row["compute"]:
            row = status_observation(manager, worker, row)
            if row["compute"].get("replaced"):
                from .compute_admission import derive

                return derive(manager, worker, row), 1
            grant = row["compute"]["grant"]
        else:
            proof(manager, worker, row, running=True)
            grant = grant_deadline(manager, row)
            local(manager, worker, row)
        out["service_expires_at"] = utc(grant)
        if "ttl_seconds" in row["compute"]:
            out.update(lifetime(row.get("create_at"), row["compute"]["ttl_seconds"], grant, time.time()))
            out.pop("warning", None)
            if warning := expiry_warning(
                row, min(grant, row["create_at"] + row["compute"]["ttl_seconds"]), time.time()
            ):
                out["warning"] = warning
            if out["short_grant"] or out["remaining_seconds"] <= checkpoint_margin(row):
                out.update(state="degraded", reason="short_grant" if out["short_grant"] else "checkpoint_due")
                out["next_argv"] = out["next_argv"][:-2] + ["checkpoint", worker]
                return out, 1
        else:
            out["expires_at"] = out["service_expires_at"]
            out["remaining_seconds"] = max(0, math.floor(grant - time.time()))
            if row.get("create_at") is not None:
                out["allocated_at"] = utc(row["create_at"])
        return out, 0
    except Timeout:
        # The profile's maintenance timer holds the lease lock while it renews, checks or retires this
        # lease (CMP-19). That is contention, not an unverified environment: report it as transient.
        out.update(
            state="pending",
            reason="lease_busy",
            detail="The lease maintenance timer is working on this lease. Retry shortly.",
            error_class="transient",
            retry_after_s=LEASE_BUSY_RETRY_S,
            cleanup_wait=action in ("down", "reap"),
        )
        return out, 1
    except (BridgeError, OSError, ValueError, OverflowError, KeyError, TypeError) as exc:
        live = action == "status" and isinstance(row, dict) and row.get("state") == "running"
        out.update(
            # A status read of a live, allocated lease reports it degraded with the cause, never refused (CMP-23).
            state="pending" if out["recovery_argv"] else "degraded" if live else "refused",
            reason=getattr(exc, "code", "environment_unverified"),
            detail=redact_text(str(exc))[:400],
            error_class=classify_failure(exc).value,
            cleanup_wait=getattr(exc, "details", {}).get("cleanup_wait", False),
        )
        return out, 1


def down(manager, worker, progress):
    """Wait only for confirmed deletion to propagate. Revalidate ownership on every poll."""
    deadline = time.monotonic() + 360
    progress("Checkpointing and retiring the compute lease.")
    report, code = command(manager, "down", worker)
    action = "down"
    while code and report.get("cleanup_wait") and time.monotonic() < deadline:
        progress(report["detail"])
        time.sleep(min(report.get("retry_after_s") or 5, max(0, deadline - time.monotonic())))
        # Lock contention before retirement started repeats down; afterwards reap continues it.
        if report.get("reason") != "lease_busy":
            action = "reap"
        report, code = command(manager, action, report["handle"] or worker)
    return report, code
