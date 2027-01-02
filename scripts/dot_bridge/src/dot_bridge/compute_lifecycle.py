"""Read and reconcile one profile-owned draft at a time."""

import argparse
import functools
import hashlib
import math
import re
import stat
import sys
import threading
import time
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path

from filelock import Timeout

from . import wire
from . import compute_machine, compute_switch
from .compute_draft import (
    check_row,
    confirmed_expiry,
    create_unconfirmed,
    field,
    grant_ended,
    has_ended,
    local,
    operation,
    other_build,
    proof,
    retire_ended,
    reply_lost,
    require,
    service_time,
    undated_service_time,
    undispatched,
    unseen_text,
)
from .compute_errors import (
    ABSENT_RPC,
    DENIED_RPC,
    NO_ACTIVE_RECORD,
    InventoryReadError,
    Outcome,
    RenewalRefused,
    classify_failure,
    of_the_moment,
    told,
)
from .compute_fleet_mark import spare
from . import compute_record
from .compute_record import NOTE, clock_text, describe, holder, quiet_deadline, soon_text, step
from .env_access import _HANDLE, RECHECK_S
from .errors import AsbRpcError, AuthError, BridgeError, CloudEnvExpiredError, redact_text
from .runtime_env import CLOCK_SKEW_TTL_SECONDS, recent_service_time, server_clock_offset
from .upstream import current_deadline

CLOCK_CHECK_SCOPE = "Renewal uses the service clock. A missing or stale service date requires a fresh service response."


# A parallel writer can move the record under a read. The read is repeated this often before it is reported.
ROW_CHANGE_TRIES = 4
FAILURES = (Exception,)


class RenewalPrecondition(BridgeError):
    """A local deadline guard prevented renewal."""


class RenewalPaused(RenewalPrecondition):
    """A local rehearsal blocked the service request."""


def result(home, worker=None, *, state="observed", reason="lease_observed", launcher=None, profile=None):
    from .install_mcp import launcher_command

    profile = profile or str(home.resolve())
    prefix = [launcher or launcher_command(), "--codex-home", profile, "compute"]
    return {
        "schema": "compute/1",
        "state": state,
        "reason": reason,
        "profile": profile,
        "handle": worker,
        "name": None,
        "condition": None,
        "lease_class": None,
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
        "lifetime": None,
        "kept_until": None,
        "age_seconds": None,
        "platform_up_seconds": None,
        "machine": None,
        "shares": None,
        "group": None,
        "restarted": None,
        "timer": None,
        "direct_tailnet": None,
        "autostart": None,
        "checkpoint": None,
        "worker": None,
        "retry_after_s": None,
        "ssh_argv": None,
        "attach_argv": None,
        "recovery_argv": None,
        "worker_action_argv": None,
        "next_argv": prefix + ["list"],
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
        from .install_mcp import launcher_command

        out = result(Path.cwd(), state="refused", reason=exc.code)
        out.update(profile=None, next_argv=[launcher_command(), "compute", "--help"])
    out.update(
        code=exc.code,
        error=redact_text(str(exc)),
        detail=redact_text(str(exc)),
        error_class=classify_failure(exc).value,
        **{
            key: exc.details[key]
            for key in ("argument", "expected", "pre_admission", "rejected_value", "next")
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
    raise BridgeError(
        "Invalid service lease deadline.", code="environment_unverified", details={"reason": "unreadable_answer"}
    )


def utc(seconds):
    return datetime.fromtimestamp(seconds, UTC).isoformat().replace("+00:00", "Z")


def allocation_time(row):
    """Service clock at allocation, or the original timestamp for older journals."""
    return row["compute"].get("service_allocated_at", row.get("create_at"))


def renewal_target(row):
    """The absolute service-clock limit. A later ordinary extend supersedes an inherited limit."""
    member = row["compute"]
    ttl = member.get("ttl_seconds") or 0
    inherited = member.get("replacement_lifetime") or {}
    if inherited.get("ttl_seconds") == ttl:
        return inherited["until"]
    return (allocation_time(row) or 0) + ttl


def row_lifetime(row, grant, now):
    return lifetime(allocation_time(row), row["compute"]["ttl_seconds"], grant, now, requested=renewal_target(row))


def lifetime(allocated, ttl, grant, now, *, requested=None):
    require(type(allocated) in (float, int) and math.isfinite(allocated), "Invalid allocation time.")
    require(type(ttl) is int and ttl > 0, "Invalid compute lifetime.")
    requested = allocated + ttl if requested is None else requested
    try:
        return dict(
            allocated_at=utc(allocated),
            requested_expires_at=utc(requested),
            service_expires_at=utc(grant),
            # Only the service ends a machine. The requested lifetime says how long the timer renews its grant.
            expires_at=utc(grant),
            # The service judges by its own clock. A PC whose clock is wrong still counts right.
            remaining_seconds=max(0, math.floor(grant - now - server_clock_offset())),
            short_grant=grant < requested,
        )
    except (ValueError, OverflowError, OSError) as exc:
        raise BridgeError("Invalid lease deadline.", code="environment_unverified") from exc


def machine_spec(manager, row):
    """The service's specification of this machine. It holds the installer that the machine was made with."""
    env = row["environment_id"]
    observer = getattr(manager, "contract_monitor", None)
    try:
        reply = manager.asb.unary(
            wire.table("asb.methods")["READ_ENVIRONMENT_SPEC"], {"environment_id": env}, timeout=20
        )
    except AsbRpcError as exc:
        if observer:
            observer.sample(row, failure=exc)
        raise
    if observer:
        observer.sample(row, reply)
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
    return spec


def spec_grant(spec):
    for part in wire.value("asb.lease_end_path").split("."):
        spec = field(spec, re.sub(r"(?<!^)(?=[A-Z])", "_", part).lower())
    return timestamp(spec)


def grant_deadline(manager, row):
    return spec_grant(machine_spec(manager, row))


def checkpoint_margin(row):
    receipt = row["compute"].get("checkpoint") or {}
    return max(60, 2 * receipt.get("duration_seconds", 0))


KEEP_LEAD_S = 10800
KEEP_QUEUE_S = 60
QUIET_LEAD_S = 5400
KEEP_RETRY_S = 600
FOREVER = float("inf")


def parse_keep_lead(value):
    from .compute_admission import seconds

    message = (
        "Choose a renewal lead from 30m to 330m. A grant lasts at most 6 hours, "
        "and a lead near that limit would renew at every visit."
    )
    try:
        lead = seconds(str(value))
    except BridgeError as exc:
        raise BridgeError(message, code="invalid_input") from exc
    if not 1800 <= lead <= 19800:
        raise BridgeError(message, code="invalid_input")
    return lead


LEAD_FORM = "Write 30m to 330m as one number with one unit, for example 300m or 5h."


@functools.lru_cache(maxsize=64)
def _file_lead(home, stamp):
    """(lead, warning) of this content of config.toml. A failed read raises, so it is not remembered."""
    from .podssh_login import read_settings

    try:
        found = read_settings(home)
    except ValueError:
        return None, setting_warning("the file is not valid TOML, so keep_lead is not read.")
    if "keep_lead" not in found:
        return None, None
    try:
        return parse_keep_lead(found["keep_lead"]), None
    except BridgeError:
        return None, setting_warning(f"keep_lead = {found['keep_lead']!r:.60} in [dot_bridge.compute] is not a lead.")


def setting_warning(what):
    return f"config.toml: {what} {LEAD_FORM} The default of {KEEP_LEAD_S // 3600} h applies."


def profile_lead(home):
    """(the lead that config.toml sets, or None; a warning about it, or None). It never raises: the timer asks."""
    try:
        info = (home / "config.toml").stat()
        if not stat.S_ISREG(info.st_mode):
            return None, setting_warning("keep_lead needs a regular file.")
        return _file_lead(home, (info.st_ino, info.st_mtime_ns, info.st_size))
    except FileNotFoundError:
        return None, None
    except Exception as exc:  # noqa: BLE001 - a file can hold what no reader foresaw, such as 20,000 brackets
        return None, setting_warning(f"keep_lead cannot be read ({type(exc).__name__}).")


def chosen_lead(keep, home=None, setting=None):
    """The lead that the user chose for this lease or its profile, or None. `setting`: `profile_lead`, if known.

    A record is a file that anything can have written: a value that no command stores does not count."""
    own = keep.get("lead_seconds")
    if type(own) in (int, float) and 1800 <= own <= 19800:
        return int(own)
    return (setting or profile_lead(home))[0] if home is not None else None


def keep_lead(keep, home=None, setting=None):
    return chosen_lead(keep, home, setting) or KEEP_LEAD_S


def another_machine(member):
    """Nobody renews a machine that is not ours any more. One with a new disk is ours, and its owner decides. The same
    for one that started again and never had a mark: in doubt a lease is renewed."""
    from .compute_session import has_new_disk

    found = member.get("replaced")
    return bool(found) and not has_new_disk(member) and not found.get("unmarked")


LAST_TIME = 253402300799  # The last second of the year 9999, which every text of a time can still show.


def keep_end(keep):
    """The end of a keep that is on. A record is a file that anything can have written: what is no time counts as
    "until turned off", because in doubt a lease is renewed."""
    until = keep.get("until")
    return until if type(until) in (int, float) and -LAST_TIME <= until <= LAST_TIME else FOREVER


def damaged_keep(row, name):
    """What is wrong with the end of a keep that is on, with the commands that set it right, or None."""
    keep = (row.get("compute") or {}).get("keep") or {}
    until = keep.get("until")
    if until is None or promised(row) != FOREVER:
        return None
    if isinstance(until, float) and until != until:
        kind = "NaN"
    elif type(until) in (int, float):
        kind = "a number outside the calendar"
    else:
        kinds = {str: "a text", bool: "true or false", list: "a list", dict: "an object"}
        kind = kinds.get(type(until), "of an unknown kind")
    return (
        f"The stored end of keep is {kind}, not a time, so the lease is renewed until you turn that off. Set it right "
        f"with dot_bridge compute keep {name} --for 48h, or with dot_bridge compute keep {name} --off."
    )


def kept_until(row):
    """The end of a requested keep: a timestamp, FOREVER, or None for a lease that nobody asked to keep."""
    keep = (row.get("compute") or {}).get("keep") or {}
    ident = ((row.get("compute") or {}).get("replacement_old") or {}).get("id")
    if ident and keep.get("replacement_guard") in (ident, f"v2-{ident}"):
        return None  # Compatibility hold for timers that predate the final inspection.
    if not keep or keep.get("off") or another_machine(row["compute"]):
        return None
    return keep_end(keep)


def is_kept(row, now):
    until = kept_until(row)
    return until is not None and until > now


RENEWED = "renewed by itself until "


def promised(row):
    """`kept_until`, if the timer does it: it renews no start that was never admitted, whatever was asked for."""
    from .compute_admission import was_admitted

    return kept_until(row) if "admission" not in row["compute"] or was_admitted(row) else None


def span_text(seconds):
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return " ".join(f"{n} {unit}" for n, unit in ((hours, "h"), (minutes, "min"), (seconds, "s")) if n)


def renewal_failing(member, grant):
    """The last try to renew failed or brought no later end, and nothing has succeeded since."""
    attempt, noted = (v if isinstance(v, dict) else {} for v in (member.get("renewal"), member.get("timer")))
    if attempt.get("failure_type"):
        return True
    if attempt.get("dispatched") and attempt.get("verified_grant") == attempt.get("observed_grant") == grant:
        # An end that was at the most when asked could not move: `extend --to-most` soon after a renewal.
        asked = attempt.get("attempt_at")
        if not isinstance(asked, (int, float)) or grant - service_time(asked) < MOST_S:
            return True
    failed = noted.get("failed") or {}
    return (failed.get("step") == "renewal" or failed.get("reason") == "reauth_required") and failed.get("at", 0) > max(
        noted.get("last_tick") or 0, attempt.get("attempt_at") or 0
    )


def no_promise(home, worker, row, grant, now, lead, living=None):
    """Why a kept lease can have less than `lead` left while the PC stays on, or None."""
    from . import compute_maintenance
    from .compute_session import alias_of

    member = row["compute"]
    if (until := promised(row)) <= grant:
        return f"the keep ends {clock_text(until)}, before this grant does, so it asks for no further renewal"
    stopping = (home / ".dot_bridge" / "env" / (worker + ".stop")).exists()
    if stopping or row.get("release_pending") or member.get("replacement_retire"):
        return "its end has begun"
    name = alias_of(member) or worker
    living = living or compute_maintenance.living(home)
    if not living():
        return f"no lease timer runs, so nothing renews it (dot_bridge compute up --resume {name} starts it)"
    if compute_maintenance.held(home, row, name):
        return "another program holds the lease timer, so nothing renews it"
    if renewal_failing(member, grant):
        return "the last renewal failed"
    if grant - service_time(now) < lead:
        return f"less than {span_text(lead)} are left now"
    if lead > QUIET_LEAD_S + compute_maintenance.VISIT_WORK_S:
        # 0.2.4 renews at its fixed keep lead plus one visit budget.
        from . import __version__

        owner = living(owner=True) or {}
        if owner.get("version") != __version__:
            version = owner.get("version") or "of unknown version"
            return (
                f"timer {version} has not confirmed the chosen lead. Run compute extend {name} --to-most before pausing"
            )
    return None


def pause_window(home, worker, row, grant, now, living=None, setting=None):
    """For a kept lease: when it ends if the PC goes off now, and the least time left or why there is none."""
    until = promised(row)
    if row.get("state") != "running" or until is None or min(until, grant) <= service_time(now):
        return {}
    lead = keep_lead(row["compute"]["keep"], home, setting)
    why = no_promise(home, worker, row, grant, now, lead, living)
    return {"ends_if_pc_off_at": utc(grant), **({"least_left_reason": why} if why else {"least_left_seconds": lead})}


def pause_summary(rows, name=None):
    kept = [row for row in rows if row.get("ends_if_pc_off_at")]
    if not kept:
        return {}
    end = min((row["ends_if_pc_off_at"] for row in kept), key=datetime.fromisoformat)
    short = [row for row in kept if "least_left_seconds" not in row]
    moment = datetime.fromisoformat(end).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    who = "the machine" if name else "the earliest kept machine"
    out = {"ends_if_pc_off_at": end}
    if not short:
        out["least_left_seconds"] = least = min(row["least_left_seconds"] for row in kept)
        held = f"While it is on and keep renews, at least {span_text(least)} are always left, within one timer visit."
    elif name:
        held = f"No least time is promised: {short[0].get('least_left_reason')}."
    else:
        held = (
            f"No least time is promised for {len(short)} of {len(kept)} kept machines: "
            "dot_bridge compute status NAME says why."
        )
    out["before_pause"] = (
        f"If this PC goes off now, {who} ends at {moment}. {held} "
        f"Before a longer pause: dot_bridge compute extend {name or '--all'} --to-most."
    )
    return out


def lifetime_text(row, grant, now):
    """`kept until TIME` or `expires in 2 h 5 min`, for people. A grant that is shorter than the request is renewed."""
    from .compute_admission import was_admitted

    until = promised(row)
    if until == FOREVER:
        return "kept until you turn it off"
    if until is not None and until > max(service_time(now), grant):
        return "kept until " + clock_text(until)
    current = service_time(now)
    left = max(0, int(grant - current) // 60)
    text = f"expires in {left // 60} h {left % 60} min" if left >= 60 else f"expires in {left} min"
    requested = renewal_target(row)
    return (
        f"{text}, {RENEWED}{soon_text(requested, current)}"
        if requested > max(current, grant) and was_admitted(row)
        else text
    )


def renewal_due(row, grant, now, ahead=0, home=None, setting=None):
    """`ahead`: how much time to allow for work that begins now. `setting`: `profile_lead`, if known."""
    from .compute_admission import was_admitted

    from . import compute_maintenance

    member = row["compute"]
    # The timer renews the stored grant on its independent thread. A guest visit can
    # still act on a newly discovered shorter grant before the scheduler sees it.
    if compute_maintenance._in_timer and not ahead and "guest_options" in member and grant == member.get("grant"):
        return False
    if another_machine(member) or ("admission" in member and not was_admitted(row)):
        return False  # A start that never passed its checks. Nobody can use it, so it ends with its first grant.
    requested = renewal_target(row)
    own = max(1800, checkpoint_margin(row)) if "guest_options" in member else 600
    previous = member.get("renewal", {})
    # Compare the grant and absolute promises on the same clock after a PC clock step.
    current = service_time(now)
    left = grant - current
    # The largest of all leads counts. The own one ends with the asked lifetime, unless keep or quiet go on.
    lead = own + ahead if grant < requested else 0
    if is_kept(row, current):
        requested = max(requested, kept_until(row))
        # The dedicated thread keeps running during repairs. Allow a minute for paced
        # starts without adding the entire repair budget to a five-hour lead.
        try:
            chosen = chosen_lead(member["keep"], home, setting)
        except Exception:  # noqa: BLE001 - nothing that is read from a file may stop a renewal
            chosen = None
        lead = max(lead, (chosen or KEEP_LEAD_S) + min(ahead, KEEP_QUEUE_S))
        if chosen is None:
            lead = max(lead, max(own, QUIET_LEAD_S) + ahead)  # Never later than before there was a setting.
        elif own > 1800:
            lead = max(lead, own + ahead)  # A long checkpoint needs its time, whatever lead was chosen.
    if quiet_deadline(member) > current:
        requested = max(requested, member["quiet_until"])
        lead = max(lead, max(own, QUIET_LEAD_S) + ahead)
    if ahead and (previous.get("unanswered") or previous.get("reauth_required")):
        return grant < requested and 0 < left <= lead  # The timer puts its long work off until one try gets through.
    if left > 1800 and 0 <= now - previous.get("attempt_at", 0) < KEEP_RETRY_S:
        return False  # There is time: ask a service that did not extend it again later.
    since = service_time(previous.get("attempt_at", now))
    retry_window = min(60, (grant - since) / 3)  # Near the end the next try comes sooner.
    just_attempted = grant in (previous.get("observed_grant"), previous.get("verified_grant")) and (
        (previous.get("dispatched", True) or previous.get("unanswered"))
        and 0 <= now - previous.get("attempt_at", 0) < retry_window
    )
    return grant < requested and 0 < left <= lead and not just_attempted


def unconfirmed_grant(member, grant):
    attempt = member.get("renewal") or {}
    return (
        attempt.get("dispatched") and attempt.get("observed_grant") == grant and attempt.get("verified_grant") != grant
    )


def expired_grant_needs_read(member, grant, now):
    if grant > service_time(now):
        return False
    if unconfirmed_grant(member, grant):
        return True
    if quiet_deadline(member) <= service_time(now):
        return False
    # Quiet pauses machine visits. Even without a dispatch receipt, check the
    # service for an extension that a full journal could not record.
    timer = member.get("timer")
    last = timer.get("expired_grant_checked_at") if isinstance(timer, dict) else None
    return not isinstance(last, (int, float)) or not 0 <= now - last < RECHECK_S


def renew_if_due(manager, worker, row, grant, now, ahead=0):
    """Renew a short service grant only within the user's requested lifetime."""
    from .compute_admission import authority_check

    member = row["compute"]
    due = renewal_due(row, grant, now, ahead, manager.home)
    if not due:
        if not expired_grant_needs_read(member, grant, now):
            return grant
        # After a crash the local grant can already be past. A read can
        # recover it, but the expired grant never justifies a new dispatch.
        with authority_check(manager, worker, row):
            local(manager, worker, row)
            observed = grant_deadline(manager, row)
        if observed == grant:
            local(manager, worker, row)
            if member.get("grant") == grant:
                if unconfirmed_grant(member, grant):
                    member["renewal"]["verified_grant"] = observed
                if quiet_deadline(member) > service_time(now):
                    timer = member.get("timer")
                    member["timer"] = {**(timer if isinstance(timer, dict) else {}), "expired_grant_checked_at": now}
                manager._store(worker, row)
        return observed
    # A timed-out request can still be in progress even when a read
    # returns the old grant. Keep the failure visible to the visit and
    # leave time for urgent retries if the request never arrived.
    if unconfirmed_grant(member, grant) and "verified_grant" not in member["renewal"]:
        from .compute_maintenance import RENEW_BUDGET_S

        # A previous request can already have succeeded. Reconcile it
        # before requiring another ownership proof for a new dispatch.
        started = time.time()
        with authority_check(manager, worker, row):
            local(manager, worker, row)
            observed = grant_deadline(manager, row)
        if observed > grant:
            return observed
        now += time.time() - started
        sent = member["renewal"].get("attempt_at", 0)
        if observed == grant and 0 <= now - sent < min(RENEW_BUDGET_S, (grant - service_time(sent)) / 3):
            raise TimeoutError(f"The earlier renewal is still unconfirmed. Check dot_bridge compute status {worker}.")
    return resume_grant(manager, worker, row, grant, now, automatic_ahead=ahead)


def timer_renewal_due(row, now, ahead, home=None, setting=None):
    """Test the timer's local snapshot before allocating a renewal thread."""
    if row is None or row.get("state") != "running" or "ttl_seconds" not in row["compute"]:
        return False
    member = row["compute"]
    if member.get("replacement_old"):
        from . import compute_replace_old

        if compute_replace_old.due(row, now):
            return True
    grant = member.get("grant")
    if grant is None or another_machine(member):
        return False
    if expired_grant_needs_read(member, grant, now):
        # An older caller may have extended this grant just before dying.
        # Quiet leases have no regular visit to discover the new deadline.
        from .compute_admission import was_admitted

        return "admission" not in member or was_admitted(row)
    return renewal_due(row, grant, now, ahead, home, setting) or clock_needed(row)


def clock_needed(row):
    from .compute_admission import was_admitted

    member = row["compute"]
    grant = member.get("grant")
    return (
        grant is not None
        and was_admitted(row)
        and not another_machine(member)
        and recent_service_time(CLOCK_SKEW_TTL_SECONDS) is None
        and max(renewal_target(row), kept_until(row) or 0, quiet_deadline(member)) > grant
    )


def renew(manager, worker, now=None, ahead=0):
    """Renew independently of the work lock, rechecking the current grant before dispatch."""
    from .compute_admission import AdmissionEvidence

    row = manager.record(worker)
    if now is None and row and row.get("state") == "running" and "ttl_seconds" in row["compute"] and clock_needed(row):
        local(manager, worker, row)
        renewal_clock(manager, row)
    now = time.time() if now is None else now
    if not timer_renewal_due(row, now, ahead, manager.home):
        return False
    member = row["compute"]
    if member.get("replacement_old"):
        from . import compute_replace_old

        if compute_replace_old.due(row, now):
            return compute_replace_old.timer(manager, worker, now)
    grant = member["grant"]
    observed = renew_if_due(manager, worker, row, grant, now, ahead)
    AdmissionEvidence.partial(member, observed).apply(manager, worker, row, renew_grant=True)
    return observed > grant


LAST_COPY_S = 1800


def must_renew_first(manager, worker, work_s):
    """After a renewal that did not get through: whether the visit puts its work off until one does. The work can take
    longer than the remaining grant. In the last half hour it goes on, because then the
    outputs are copied. A lease that its user ends never waits."""
    row = manager.record(worker)
    if row is None or row.get("state") != "running" or manager._stop_request(worker).exists():
        return False
    return max(LAST_COPY_S, checkpoint_margin(row)) < row["compute"]["grant"] - service_time() <= work_s


def passes(exc, grant):
    """Nobody is told of a refusal of the moment, unless the lease ends soon."""
    return of_the_moment(exc) and grant - service_time() > WARN_LEAD_S


def ask_to_renew(manager, row, grant):
    """The request itself, right after the proof that the machine is ours. So a refusal that names neither the account
    nor the machine is one of the moment (RenewalRefused): the lease goes on, and the next try decides."""
    from .compute_maintenance import paused

    if paused(manager.home, row["compute"].get("generation")):
        raise RenewalPaused(
            "An away test paused renewal on this PC. Check the grant with compute back.", code="lease_busy"
        )
    try:
        manager.asb.unary(
            wire.table("asb.methods")["RESUME_MANAGED_ENVIRONMENT"],
            {"environment_id": row["environment_id"]},
            timeout=20,
        )
    except AsbRpcError as exc:
        rpc = str(exc.rpc_code or "").upper()
        named = rpc in DENIED_RPC or rpc in ABSENT_RPC or exc.status_code in (401, 403, 404, 410)
        if (
            named
            or isinstance(exc, (AuthError, CloudEnvExpiredError))
            or classify_failure(exc) == Outcome.TRANSIENT
            or getattr(exc, "code", None) == "cyber_policy"
        ):
            raise
        raise RenewalRefused(
            f"The service refused to renew this lease for the moment. The lease is not lost: it runs until {utc(grant)}. "
            "Such a refusal passes in about 2 minutes."
        ) from exc


_clock_lock = threading.Lock()
_clock_read = None  # The request for the time that runs now.


def read_clock(manager, row):
    """Any answer of the service dates all leases of this process, also a refusal. So threads that need the time at the
    same moment share one request and its failure. Returns the failure, or None."""
    from concurrent.futures import Future

    global _clock_read
    with _clock_lock:
        shared, asks = _clock_read, _clock_read is None
        if asks:
            shared = _clock_read = Future()
    if not asks:
        until = current_deadline()
        try:
            return shared.exception(None if until is None else max(0, until - time.monotonic()))
        except TimeoutError as exc:
            return exc
    failure = TimeoutError("The request for the time of the service was interrupted.")
    try:
        manager.service.status(row["environment_id"])
        failure = None
    except Exception as exc:  # noqa: BLE001 - the callers raise it
        failure = exc
    finally:
        with _clock_lock:
            _clock_read = None
        shared.set_result(None) if failure is None else shared.set_exception(failure)
    return failure


def renewal_clock(manager, row, *, answered=False):
    """Ask for the clock only if we lack both a recent date and a successful service reply."""
    current = recent_service_time(CLOCK_SKEW_TTL_SECONDS)
    if current is None and not answered:
        failure = read_clock(manager, row)
        current = recent_service_time(CLOCK_SKEW_TTL_SECONDS)
        if current is None and failure is not None:
            raise failure
    if current is None:
        return undated_service_time()
    return current


@contextmanager
def allow_journal_failure(manager, worker):
    from . import lease_space

    try:
        yield
    except OSError as exc:
        if exc.errno not in lease_space.WRITE_ERRORS:
            raise
        lease_space.failed(manager.home, worker, exc.errno)


def resume_grant(manager, worker, row, grant, now, *, before_dispatch=None, automatic_ahead=None):
    from . import compute_revive, lease_space
    from .compute_admission import FAILURES, authority_check, unavailable

    from .compute_maintenance import paused

    if paused(manager.home, worker):
        if automatic_ahead is not None:
            return grant
        raise RenewalPaused(
            "An away test paused renewal on this PC. Check the grant with compute back.", code="lease_busy"
        )
    member = row["compute"]
    wall = time.time()
    attempt = dict(attempt_at=now, observed_grant=grant, dispatched=False)

    def store_attempt():
        try:
            manager._store(worker, row)
        except OSError as exc:
            if exc.errno in lease_space.WRITE_ERRORS:
                lease_space.failed(manager.home, worker, exc.errno)
            raise

    try:
        with authority_check(manager, worker, row):
            proof(manager, worker, row, renewing=True)
        local(manager, worker, row)
        # Ownership requests can supply the first corrected service date after a PC clock change.
        if automatic_ahead is not None and (
            manager._stop_request(worker).exists()
            or not renewal_due(row, grant, now + (time.time() - wall), automatic_ahead, manager.home)
        ):
            return grant
        warning = lease_space.marker(manager.home, worker)
        if automatic_ahead is not None or warning.exists():
            # Even an absent warning file says nothing about a dispatch on a full
            # volume. Check the service before publishing another dispatch intent.
            with authority_check(manager, worker, row):
                observed = grant_deadline(manager, row)
            local(manager, worker, row)
            if row.get("state") != "running" or another_machine(member) or manager._stop_request(worker).exists():
                return observed
            if observed > grant or automatic_ahead is None and observed != grant:
                return observed
            if automatic_ahead is not None:
                if not renewal_due(row, observed, now + (time.time() - wall), automatic_ahead, manager.home):
                    return observed
                if observed < grant:
                    # Do not put this off until the next timer pass: there may
                    # only be seconds left. The receipt must name the real grant.
                    grant = attempt["observed_grant"] = observed
                    member["grant"] = min(member.get("grant", grant), grant)
        if before_dispatch is not None:
            before_dispatch()
        # Whoever ends this machine stores that first and then waits for this lock and for this entry of the journal.
        with compute_revive.sending(manager, worker):
            attempt.update(dispatched=True, attempt_at=now + (time.time() - wall))
            member["renewal"] = attempt
            with allow_journal_failure(manager, worker):
                manager._store(worker, row)
            local(manager, worker, row)
            if row.get("state") != "running" or manager._stop_request(worker).exists() or another_machine(member):
                attempt["dispatched"] = False
                raise RenewalPrecondition(
                    "The lease is retiring or has been replaced. Check its current status.", code="lease_changed"
                )
            with authority_check(manager, worker, row):
                answered = False
                compute_revive.before_sending(manager, worker, row)
                try:
                    ask_to_renew(manager, row, grant)
                    answered = True
                finally:
                    compute_revive.after_sending(manager, worker, answered)
                observed = grant_deadline(manager, row)
    except FAILURES as exc:
        local(manager, worker, row)
        if isinstance(exc, RenewalPaused):
            attempt["dispatched"] = False
        member["renewal"] = {**attempt, "failure_type": type(exc).__name__, "unanswered": unavailable(exc)}
        if passes(exc, grant):
            member["renewal"]["passing"] = True
        if getattr(exc, "code", None) == "reauth_required":
            member["renewal"]["reauth_required"] = True
        try:
            store_attempt()
        except OSError as save_error:
            if save_error.errno not in lease_space.WRITE_ERRORS:
                raise
        raise
    local(manager, worker, row)
    # Older timers reconcile an interrupted dispatch only while verified_grant
    # is absent. Publish a changed grant and its verification in the same save.
    if member.get("grant") == grant:
        member["grant"] = observed
    member["renewal"]["verified_grant"] = observed
    try:
        store_attempt()
    except OSError as exc:
        exc.verified_grant = observed
        raise
    with suppress(OSError):
        warning.unlink(missing_ok=True)
    return observed


def repeat_row_change(call):
    """Repeat an operation that a parallel writer of the same record interrupted. Nothing was decided yet."""

    @functools.wraps(call)
    def repeated(manager, lease, *args):
        from .compute_draft import LeaseRowChanged

        for attempt in range(ROW_CHANGE_TRIES):
            try:
                return call(manager, lease, *args)
            except LeaseRowChanged as exc:
                if attempt + 1 == ROW_CHANGE_TRIES:
                    return _refused(result(manager.home, handle_name(manager, lease)), exc), 1
                time.sleep(0.2)

    return repeated


def handle_name(manager, lease):
    from .compute_session import resolve_handle

    try:
        return resolve_handle(manager, lease)
    except BridgeError:
        return None


def _refused(out, exc):
    out.update(
        state="refused",
        reason=getattr(exc, "code", type(exc).__name__),
        detail=told(exc, name=out.get("handle")) or type(exc).__name__,
        error_class="local_precondition" if isinstance(exc, RenewalPrecondition) else classify_failure(exc).value,
        clock_check_scope=CLOCK_CHECK_SCOPE,
    )
    return out


@repeat_row_change
def compute_extend(manager, lease, ttl=None):
    """Request at least ttl from this call. Return the compute/1 report and CLI exit code.

    Without a ttl it asks for the most that the service grants now, whatever is left. In the quiet time of a lease it
    asks only the service and not the machine.

    Runs beside a repair or certification: it needs the service's word about the lease, not the work lock."""
    from .cloud_worker_env import require_compute_config
    from .compute_admission import AdmissionEvidence, authority_check, seconds
    from .compute_draft import LeaseRowChanged
    from .compute_errors import stderr_detail
    from .compute_session import Replaced, resolve_handle

    out = result(manager.home)
    started = time.time()
    start_tick = time.monotonic()
    try:
        duration = None if ttl is None else seconds(ttl)
        worker = resolve_handle(manager, lease)
        out["handle"] = worker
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
        require(row.get("state") == "running" and not another_machine(member), "Lease is retired or replaced.")
        require_compute_config((member.get("publication") or {}).get("name"))
        allocated = allocation_time(row)
        require(isinstance(allocated, (float, int)) and "ttl_seconds" in member, "Missing allocation lifetime.")
        note = None
        calm = duration is None or quiet_deadline(member) > service_time()
        evidence = AdmissionEvidence.read(manager, worker, row) if member.get("ssh") and not calm else None
        if evidence is not None and evidence.failure is not None:
            if isinstance(evidence.failure, LeaseRowChanged):
                raise evidence.failure
            with allow_journal_failure(manager, worker):
                evidence.apply(manager, worker, row)
            code = getattr(evidence.failure, "code", None)
            ours = isinstance(evidence.failure, Replaced) and not another_machine(member)
            if not ours and (
                isinstance(evidence.failure, Replaced)
                or (classify_failure(evidence.failure) == Outcome.REFUSED and code != "environment_unverified")
            ):
                raise evidence.failure
            # Renewal is a service grant. A machine that cannot answer, restarted or needs a repair must not lose it
            # (CMP-23): the service's own proof of ownership below decides.
            note = "Renewed at the service only; the machine did not pass its check. " + (
                stderr_detail(str(evidence.failure)) or type(evidence.failure).__name__
            )
            evidence = None
        if evidence is not None:
            grant = evidence.grant
        else:
            with authority_check(manager, worker, row):
                proof(manager, worker, row, renewing=True)
                grant = grant_deadline(manager, row)
            evidence = AdmissionEvidence.partial(member, grant)
        current = renewal_clock(manager, row, answered=True) - (time.monotonic() - start_tick)
        requested_ttl = max(member["ttl_seconds"], math.ceil(current - allocated + (duration or 0)))
        target = allocated + requested_ttl
        utc(target)

        def check_time(grant):
            if renewal_clock(manager, row, answered=True) >= grant:
                raise RenewalPrecondition("The service grant has expired.", code="lease_expired")

        if member.get("grant") is None or grant < member["grant"]:
            with allow_journal_failure(manager, worker):
                AdmissionEvidence.partial(member, grant).apply(manager, worker, row)

        def confirm_observation():
            check_time(grant)
            with allow_journal_failure(manager, worker):
                evidence.apply(manager, worker, row)

        previous = grant
        if duration is None or grant < target:
            check_time(grant)
            grant = resume_grant(manager, worker, row, grant, started, before_dispatch=confirm_observation)
        else:
            confirm_observation()
        out["service_expires_at"] = utc(grant)
        AdmissionEvidence.partial(member, grant).apply(manager, worker, row, renew_grant=True)
        check_time(grant)
        member["ttl_seconds"] = max(requested_ttl, member["ttl_seconds"])
        if duration is None:  # The end of the grant is what was asked for.
            member["ttl_seconds"] = max(member["ttl_seconds"], math.floor(grant - allocated))
        manager._store(worker, row)
        out = projection(manager.home, worker, row)
        out.update(clock_check_scope=CLOCK_CHECK_SCOPE, previous_expires_at=utc(previous))
        if note:
            out["guest"] = note[:400]
        if out["short_grant"] and duration is not None:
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
        if duration is None and grant <= previous:
            return out, not_moved(out, grant)
        return out, 0
    except OSError as exc:
        from . import lease_space

        if exc.errno not in lease_space.WRITE_ERRORS:
            return _refused(out, exc), 1
        lease_space.failed(manager.home, worker, exc.errno)
        known = getattr(exc, "verified_grant", None)
        if known is None:
            known = out.get("service_expires_at")
        else:
            known = utc(known)
        out.update(
            state="degraded",
            reason="lease_journal_failed",
            service_expires_at=known,
            detail=(f"The service verified the grant until {known}. " if known else "")
            + (lease_space.MESSAGE if exc.errno in lease_space.CAPACITY_ERRORS else lease_space.IO_MESSAGE),
        )
        return out, 1
    except LeaseRowChanged:
        raise
    except RenewalRefused as exc:
        _refused(out, exc).update(state="pending", retry_after_s=exc.details["retry_after_s"])
        wish = ["--to-most"] if ttl is None else ["--ttl", ttl]
        out["next_argv"] = [*out["next_argv"][:-1], "extend", worker, *wish]
        return out, 1
    except Exception as exc:
        return _refused(out, exc), 1


AT_MOST = "lease_at_most"
MOST_S = 6 * 3600 - 300  # The service granted 6 hours from the request on each time (measured), less some minutes.


def not_moved(out, grant):
    """`--to-most` got its answer, and the end is where it was. Returns the exit code."""
    if grant - service_time() >= MOST_S:
        out.update(
            reason=AT_MOST, detail=f"The end did not move: {utc(grant)} is the most that the service grants now."
        )
        return 0
    out.update(
        state="degraded",
        reason="lease_not_extended",
        detail=f"The service took the request and left the end at {utc(grant)}. Run the command again in 2 minutes. The "
        "lease timer also goes on asking before the end, as long as the lease is to be kept.",
        error_class=Outcome.TRANSIENT.value,
        retry_after_s=120,
    )
    return 1


def for_each(manager, names, call):
    """`call(manager, name)` for several leases, four at a time: one report with a row for each of them."""
    from concurrent.futures import ThreadPoolExecutor

    from .env_access import Environments

    if len({name.removesuffix(".dbr") for name in names}) != len(names):
        raise BridgeError("Name each lease once.", code="invalid_input")

    def one(name):
        report, code = call(Environments(manager.home, manager.backend, manager.asb), name)
        return {**report, "name": report.get("name") or name, "exit_code": code}

    with ThreadPoolExecutor(min(4, len(names))) as pool:
        rows = list(pool.map(one, names))
    return {"machines": rows}, int(any(row["exit_code"] for row in rows))


ENDS = ("NAME", "ENDED BEFORE", "ENDS NOW", "LEFT", "RESULT")


def ends_table(report):
    """One line for each lease of `compute extend` or `compute quiet`, and what went wrong below."""

    def cells(row):
        ends, left = row.get("service_expires_at"), row.get("remaining_seconds")
        done = "already at the most" if row.get("reason") == AT_MOST else "ok"
        result = done if not row["exit_code"] else row.get("reason") or row.get("state") or "failed"
        result = "skipped" if row.get("skipped") else result
        return (
            row["name"],
            row.get("previous_expires_at") or "-",
            ends or "-",
            "-" if left is None else compute_machine.span(left),
            result + (f", quiet until {row['quiet_until']}" if row.get("quiet_until") else ""),
        )

    rows = [ENDS, *map(cells, report["machines"])]
    widths = [max(len(row[i]) for row in rows) for i in range(len(ENDS))]
    lines = ["  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip() for row in rows]
    return "\n".join([*lines, *(f"{r['name']}: {r['detail']}" for r in report["machines"] if r.get("detail"))])


def parse_until(value):
    """An absolute end: ISO 8601. Without an offset it is the local time of this PC."""
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return moment.timestamp()
    except (ValueError, OverflowError, OSError) as exc:
        raise BridgeError(
            "Use a time such as 2030-12-31T18:00 (local time) or 2030-12-31T18:00Z (UTC).", code="invalid_input"
        ) from exc


def keep_request(duration=None, until=None, off=False, now=None):
    from .compute_admission import seconds

    now = service_time() if now is None else now
    if off:
        return {"off": True, "set_at": now}
    end = None if duration is None else now + seconds(duration)
    if until is not None:
        end = parse_until(until)
        if end <= now:
            raise BridgeError("The --until time is in the past.", code="invalid_input")
    return {"until": end, "set_at": now}


def quiet_notice(row):
    until = quiet_deadline((row or {}).get("compute") or {})
    if until > service_time():
        return f"Quiet until {utc(until)}. Machine visits pause and lease renewal continues."
    return None


def quiet(manager, lease, until):
    from .compute_admission import was_admitted
    from .compute_draft import state
    from .compute_maintenance import ensure
    from .compute_session import require_same_disk, resolve_handle

    out = result(manager.home)
    try:
        worker = resolve_handle(manager, lease)
        out["handle"] = worker
        # Drain a visit already doing work. Later visits re-read the window under this same lock.
        from uuid import uuid4
        from . import compute_probe_quiet

        with operation(manager, worker, wait=3, action="quiet"):
            with state(manager, worker):
                end = keep_request(until=until)["until"]
                row = manager.record(worker)
                require(row and row.get("state") == "running", "Choose a running compute lease.")
                member = local(manager, worker, row)
                require_same_disk(member)
                require(
                    was_admitted(row)
                    and not member.get("replaced")
                    and not row.get("release_pending")
                    and member.get("grant", 0) > service_time()
                    and "ttl_seconds" in member,
                    "Choose an admitted lease with an active, renewable grant.",
                )
                pending = member.get("probe_quiet_pending") or {}
                previous = [member.get("probe_quiet_token"), pending.get("id")]
                token = pending["id"] if pending.get("until") == end else uuid4().hex
                member.update(quiet_until=end, probe_quiet_pending={"id": token, "until": end})
                manager._store(worker, row)
            waited = compute_probe_quiet.drain(manager, row, worker, end, previous, token, utc(end))
            with state(manager, worker):
                local(manager, worker, row)
                row["compute"].pop("probe_quiet_pending", None)
                row["compute"]["probe_quiet_token"] = token
                manager._store(worker, row)
        out = projection(manager.home, worker, row)
        out.update(
            reason="lease_quiet",
            timer_process=ensure(manager.home),
            probes_drained=True,
            probe_drain_seconds=waited,
            detail=f"Guest probes drained in {waited:.2f} s. Lease renewal continues.",
        )
        if not compute_probe_quiet.sampled_service_clock():
            out["clock_check_scope"] = CLOCK_CHECK_SCOPE
            out["detail"] += " No fresh service time was available. The deadline uses the PC clock."
        return out, 0
    except Exception as exc:
        return _refused(out, exc), 1


TIMER_START_S = 5


def timer_lives(home, ensured):
    """Whether the lease timer runs. One that `ensure` has just started takes its lock a moment later."""
    from .compute_maintenance import alive

    end = time.monotonic() + (TIMER_START_S if ensured == "started" else 0)
    while not (found := alive(home)) and time.monotonic() < end:
        time.sleep(0.1)
    return found


def keep(manager, lease, *, duration=None, until=None, off=False, request=None, renew_below=None):
    """`compute keep`: the timer renews the service grant until the given time, or until --off."""
    from .compute_draft import state
    from .compute_maintenance import ensure, living
    from .compute_session import resolve_handle

    out = result(manager.home)
    worker = None
    try:
        if off and renew_below is not None:
            raise BridgeError("Use --renew-below when enabling keep. Omit it with --off.", code="invalid_input")
        lead = None if renew_below is None else parse_keep_lead(renew_below)
        worker = resolve_handle(manager, lease)
        out["handle"] = worker
        if request is None:
            if not off and (duration is not None or until is not None):
                snapshot = manager.record(worker)
                if snapshot is not None:
                    local(manager, worker, snapshot)
                    request = keep_request(duration, until, now=renewal_clock(manager, snapshot))
            request = request or keep_request(duration, until, off)
        if lead is not None:
            request = {**request, "lead_seconds": lead}
        with state(manager, worker):
            row = manager.record(worker)
            if row is None:
                out.update(state="refused", reason=NO_ACTIVE_RECORD, detail="No active compute lease.")
                return out, 1
            member = local(manager, worker, row)
            require(row.get("state") == "running" and "ttl_seconds" in member, "The lease is being retired.")
            require(off or not another_machine(member), "Cannot renew a replaced machine.")
            before = member.get("keep") or {}
            if not request.get("off") and not before.get("off") and (lead := chosen_lead(before)) is not None:
                request = {"lead_seconds": lead, **request}  # A lead that is given now wins.
            member["keep"] = request
            manager._store(worker, row)
        timer = ensure(manager.home)
        out = projection(manager.home, worker, row, living=living(manager.home, lambda home: timer_lives(home, timer)))
        out.update(reason="keep_off" if off else "lease_kept", timer_process=timer)
        out.update(pause_summary([out], out.get("name") or worker))
        if off:
            out["detail"] = f"The timer no longer renews this lease: {out.get('lifetime')}."
        else:
            end = out["service_expires_at"]
            from .compute_admission import prefix
            from .compute_session import command_text

            argv = prefix(manager) + ["extend", lease, "--to-most"]

            deadline = f"The current grant lasts at least until {end}." if end else "The service deadline is unknown."
            out.update(
                offline_until=end,
                offline_extend_argv=argv,
                renews_while_pc_off=False,
                detail=f"Nothing renews while the PC is off. {deadline} Before switching it off, run {command_text(argv)}.",
            )
        return out, 0
    except OSError as exc:
        from . import lease_space

        if not worker or request is None or off or request.get("off") or exc.errno not in lease_space.WRITE_ERRORS:
            return _refused(out, exc), 1
        lease_space.failed(manager.home, worker, exc.errno)
        # An explicit end already covered by the recorded grant needs no longer grant.
        latest = manager.record(worker)
        end = request.get("until")
        if latest and end is not None and latest["compute"].get("grant", 0) >= end:
            out = projection(manager.home, worker, latest)
        else:
            out, _ = compute_extend(manager, worker)
        out.update(
            state="degraded",
            reason="keep_unconfirmed",
            detail="The PC could not confirm the keep setting. "
            + (out.get("detail") or f"Service grant: {out['service_expires_at']}."),
        )
        out["detail"] += " Repair the lease journal volume and repeat compute keep."
        return out, 1
    except Exception as exc:
        return _refused(out, exc), 1


WARN_LEAD_S = 1800


def needs_warning(row, deadline):
    member = row["compute"]
    seen = member.get("unsaved")
    if not seen or member.get("replaced"):
        return True  # A renewal request cannot keep a replaced machine alive.
    renewing = is_kept(row, deadline) or max(renewal_target(row), quiet_deadline(member)) > deadline
    renewal = member.get("renewal") or {}
    return not renewing or bool(
        renewal.get("failure_type")
        or renewal.get("verified_grant") == renewal.get("observed_grant") == deadline
        or ((member.get("timer") or {}).get("failed") or {}).get("step") == "renewal"
    )


def expiry_warning(row, deadline, now, worker="LEASE"):
    if not 0 < deadline - service_time(now) <= WARN_LEAD_S:
        return None
    from .compute_warning import amount, measurement

    if not needs_warning(row, deadline):
        return None
    text = f"Compute lease ends at {utc(deadline)}."
    seen = measurement(row["compute"], now)
    text += f" {amount(seen)}" if seen else " Unsaved work has not been measured."
    if row["compute"].get("replaced"):
        return f"{text} The machine was replaced. Retry the final copy with dot_bridge compute down {worker}."
    if row["compute"].get("admission") == "incomplete":
        from .compute_admission import was_admitted

        if not was_admitted(row):
            return f"{text} The timer cannot renew an unfinished start. Run dot_bridge compute up --resume {worker}."
    if is_kept(row, deadline):
        # The timer has tried since the keep threshold before the end.
        failure = (row["compute"].get("renewal") or {}).get("failure_type")
        why = f" (last attempt: {failure})" if failure else ""
        return f"{text} It is to be kept, but the timer has not renewed it{why}. Run dot_bridge compute extend {worker} --ttl 1h."
    if seen:
        return f"{text} Run dot_bridge compute save {worker}."
    return f"{text} Save declared outputs now, or keep it for an hour with dot_bridge compute keep {worker} --for 1h."


@contextmanager
def warn_during_command(manager, worker, say=lambda text: print(text, file=sys.stderr, flush=True)):
    """Observe journal changes while the foreground command owns stderr."""
    stop = threading.Event()
    last = None

    def check():
        nonlocal last
        try:
            row = manager.record(worker)
            if row and row.get("state") == "running":
                member = row["compute"]
                deadline = member["grant"]
                warning = expiry_warning(row, deadline, time.time(), worker)
                if member.get("replacement_old"):
                    from .compute_replace_old import status

                    warning = " ".join(filter(None, (status(member)["old_notice"], warning)))
                key = (deadline, bool(member.get("unsaved")), member.get("replacement_old"))
                if warning and key != last:
                    say(warning)
                    last = key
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
    if not member.get("uml_identity"):
        return
    now = clock()
    left = grant - service_time(now)
    due = []
    for minutes in (30, 5):
        previous = member.get("deadline_warnings", {}).get(str(minutes), {})
        if 0 < left <= minutes * 60 and not (previous.get("deadline") == grant and previous.get("delivered")):
            due.append(str(minutes))
    if not due or not (message := expiry_warning(row, grant, now, worker)):
        return
    # An independent renewal can finish while this visit is using its earlier observation.
    current = manager.record(worker)
    if not current or current.get("state") != "running":
        return
    recorded = current["compute"].get("grant")
    if recorded != member.get("grant") and recorded is not None and recorded > grant:
        return
    try:
        with authority_check(manager, worker, row):
            reply = direct(manager, row, ["sudo", "-n", "wall", message], timeout_ms=10000)
        delivered = reply.get("exit_code") == 0
    except FAILURES:
        delivered = False
    local(manager, worker, row)
    for key in due:
        member.setdefault("deadline_warnings", {})[key] = dict(deadline=grant, at=now, delivered=delivered)
    if delivered:
        member["warned_deadline"] = grant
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
    """Record a timer tick whose work could not finish: the guest or its route was busy (CMP-40), or the platform
    has stopped the machine for now.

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


PROOF_S = 120
UNSETTLED_S = 1800


def proof_due(member, now, closely=False):
    """The next visit proves the machine again. In the half hour after a restart it does so at each second visit: on
    27 December 2026 most machines went away again 16 to 22 minutes after a good repair."""
    age = now - (member.get("proof") or {}).get("wall", 0)
    back = now - (member.get("restarted") or {}).get("at", 0)
    limit = 0 if closely else PROOF_S / 2 if 0 <= back < UNSETTLED_S else PROOF_S
    return not 0 <= age < limit  # A proof of the future: the clock of this PC went back.


def out_of_reach(exc):
    """The machine is away for now: the service says that it stopped or connects, or there is no way to it. A list of
    computers that came in part says nothing about it."""
    from .compute_admission import unavailable
    from .compute_draft import CONTAINER_STOPPED
    from .compute_errors import reason_of

    return (unavailable(exc) or reason_of(exc) == CONTAINER_STOPPED) and not of_the_moment(exc)


def another_life(manager, worker, row):
    """While the next admission of a guest waits: the guest ended or started again since the last one."""
    from . import compute_guest
    from .compute_errors import reason_of

    try:
        observed = compute_guest.seen(manager, worker, row)
    except BridgeError as exc:
        if reason_of(exc) != "guest_unavailable":
            raise
        return True
    listener = row["compute"].get("ssh") or {}
    return any(observed.get(k) != listener.get(k) for k in ("pid", "birth", "port")) and not compute_guest.router_only(
        listener, observed
    )


def maintain(manager, worker, row, *, now=None):
    """Run under this lease's operation lock after fresh ownership checks."""
    from .compute_checkpoint import copy_outputs
    from .compute_maintenance import long_work, time_for_repair
    from .compute_session import Restarted

    clock_override = now
    now = time.time() if now is None else now
    member = row["compute"]
    from .compute_admission import FAILURES, AdmissionEvidence, awaiting_commit, early_route, record_failure

    clock = time.time if clock_override is None else lambda: clock_override
    cached = member.get("grant") if "guest_options" in member else None
    urgent = cached is not None and renewal_due(row, cached, clock(), 0, manager.home)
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
    away = False
    if "admission" in member:
        completed = member.get("checks_completed_at") or 0
        if (
            member.get("usable_at")
            and member.get("usable_revision") == member.get("admission_revision", 0)
            and not member.get("admitted_at")
            and member.get("admission") == "certifying"
            and not member.get("replaced")
            and not member.get("restart")
            and not member.get("guest_stopped")
            and (completed < member["usable_at"] or not 0 <= now - completed < KEEP_PASS_S)
            and time_for_repair()
        ):
            # The foreground process ended mid-pass or the completed checks expired. A timer visit owns the same exclusive operation lock.
            readmit(manager, worker, row)
        if repeats_guest_admission(manager, member, now):
            member["guest_repair_pending"] = True
        elif waits_for_admission(member) and proof_due(member, now):
            # The pause after an incomplete pass is for the life that failed. Another restart does not wait.
            step("checking the machine")
            try:
                proof(manager, worker, row, running=True)
                if another_life(manager, worker, row):
                    member["guest_repair_pending"] = True
            except FAILURES as exc:
                record_failure(manager, worker, row, exc)
                if out_of_reach(exc):
                    busy_tick(manager, worker, row)
                raise
        if (
            now < grant
            and (member["admission"] == "admitted" or member.get("guest_repair_pending"))
            and not member.get("replaced")
            and member.get("guest_retry", {}).get("at", 0) <= now  # A start that found no network waits.
            and (
                proof_due(member, now, getattr(manager, "look_closely", False) is True)
                or (member.get("guest_repair_pending") and early_route(member))  # Logins go on. The checks begin now.
                or (member.get("relay_due") and not member.get("guest_stopped"))
                or (member.get("restart") and "guest_options" not in member)
            )
        ):
            step("checking the machine")
            plain = "guest_options" not in member
            if plain and member.get("restart") and not awaiting_commit(manager, member, now):
                if not time_for_repair():
                    return False  # The timer has the time for it.
                readmit(manager, worker, row)
            if "guest_options" in member and member.get("uml_identity") and not member.get("guest_stopped"):
                from . import compute_guest, compute_session
                from .compute_admission import admit

                # Authenticate the allocation independently of the supervisor before asking it to repair.
                try:
                    # The command that restarted it has just proven both, and the admission below asks them again.
                    proven = member.get("guest_repair_pending") and early_route(member)
                    listener = observed = member.get("ssh") or {}
                    if not proven:
                        proof(manager, worker, row, running=True)
                        with long_work():  # A guest that is down boots in this call.
                            observed = compute_guest.seen(manager, worker, row, "up")
                        previous_route = member.get("guest_route")
                        compute_guest.record_network(member, observed)
                        if previous_route != member.get("guest_route"):
                            manager._store(worker, row)
                    if not member.get("guest_repair_pending") and compute_guest.router_only(listener, observed):
                        compute_guest.follow(member, observed)
                        listener = member["ssh"]
                    if member.get("guest_repair_pending") or any(
                        observed.get(k) != listener.get(k) for k in ("pid", "birth", "port")
                    ):
                        member["guest_repair_pending"] = True
                        member.setdefault("restart", {"at": now, "reason": "restarted"})
                        manager._store(worker, row)
                        if not time_for_repair():
                            return False
                        step("the guest restarted; admitting it again", repairing=True)
                        with long_work():
                            admitted = admit(manager, worker, row)
                        if admitted:
                            member.pop("guest_repair_pending", None)
                            member["recovery_certifying"] = True
                            manager._store(worker, row)
                    else:
                        compute_session.start_portal(manager, worker, row)
                except FAILURES as exc:
                    from .compute_admission import not_ours, unavailable

                    if member.get("guest_repair_pending") and not unavailable(exc) and not not_ours(exc):
                        local(manager, worker, row)
                        member.pop("guest_repair_pending")
                        manager._store(worker, row)
                    record_failure(manager, worker, row, exc)
                    if unavailable(exc):
                        busy_tick(manager, worker, row)
                    raise
            evidence = AdmissionEvidence.read(manager, worker, row)
            grant = evidence.apply(manager, worker, row, grant_cap=grant)
            if plain and isinstance(evidence.failure, Restarted):
                if not time_for_repair():
                    return False
                readmit(manager, worker, row)
            away = evidence.failure is not None and out_of_reach(evidence.failure)
        else:
            if member.get("guest_optional_route") and member["admission"] == "admitted" and not member.get("replaced"):
                from .compute_guest import refresh_route

                refresh_route(manager, worker, row)
            if grant != member.get("grant"):
                AdmissionEvidence.partial(member, grant).apply(manager, worker, row, renew_grant=True)
    # The requested lifetime only says how long the timer renews. The service alone ends a machine.
    deadline = grant
    local(manager, worker, row)
    now = time.time() if clock_override is None else clock_override
    if service_time(now) >= deadline:
        # That end can be old: a repair takes minutes, and a command or another PC extends the lease meanwhile. The
        # clock of this PC can have jumped, too. Only the answer of this moment ends the lease, never an outage.
        from .compute_admission import authority_check

        with authority_check(manager, worker, row):
            deadline = grant_deadline(manager, row)
        if "admission" in member:  # The checks that admit a repaired machine read the stored end.
            AdmissionEvidence.partial(member, deadline).apply(manager, worker, row, renew_grant=True)
        now = time.time() if clock_override is None else clock_override
    if service_time(now) >= deadline:
        if not confirmed_expiry(row, deadline, now):
            busy_tick(manager, worker, row)
            return False
        retire_ended(manager, worker, row)
        manager._stop(worker, row)
        return True
    previous = (member.get("checkpoint") or {}).get("verified_at", 0)
    if previous > now:
        previous = 0  # The clock of this PC went back. Else nothing is copied until it is there again.
    due = min(previous + 300, deadline - checkpoint_margin(row))
    if member.get("replaced"):
        member["timer"] = dict(last_tick=now, next_due=min(deadline, now + RECHECK_S))
        manager._store(worker, row)
        return False
    if member.get("recovery_certifying"):
        # The login comes first: a copy of the outputs can take many minutes, and the admission does not depend on it.
        # The copies do not depend on the admission either.
        busy_tick(manager, worker, row)
        with suppress(*FAILURES):
            commit_recovery(manager, worker, row)
        row = manager.record(worker)
        if row is None or row.get("state") != "running":
            return False
        member = row["compute"]
    gone = "guest_retry" in member  # No guest to look into or to copy from until a start finds the network.
    if member.get("admission") == "admitted" and not gone:
        # A machine that is away is looked at in each visit, so that two misses say it within 1 to 2 minutes.
        compute_machine.observe(manager, worker, row, **({"at_once": True} if away else {}))
        if member.get("direct_tailnet"):
            from .direct_tailnet import observe as observe_road

            observe_road(manager, worker, row)
        if member.get("shares"):
            from .compute_share import tend

            tend(manager, worker, row)
        if member.get("group"):
            from .compute_group import tend as tend_group

            tend_group(manager, worker, row)
    if not gone and due <= now and (previous < deadline - checkpoint_margin(row) or previous + 300 <= now):
        try:
            step("copying the declared outputs")
            with long_work():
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
    from .compute_maintenance import _in_timer

    if _in_timer and not away and not gone and deadline - service_time(clock()) > checkpoint_margin(row) + 3:
        from .compute_unsaved import measure

        measure(manager, worker, row, clock())
    tick = time.time()
    next_copy = checkpoint["verified_at"] + 300 if checkpoint else tick
    if gone:
        next_copy = tick + RECHECK_S
    margin_at = deadline - checkpoint_margin(row)
    next_due = min(deadline, next_copy, tick + RECHECK_S)
    if checkpoint and checkpoint["verified_at"] < margin_at:
        next_due = min(next_due, margin_at)
    member["timer"] = dict(last_tick=tick, next_due=next_due)
    manager._store(worker, row)
    commit_recovery(manager, worker, row)
    return False


def waits_for_admission(member):
    """The first pass after a restart of the guest ended incomplete."""
    return (
        "guest_options" in member
        and bool(member.get("restart") and member.get("admitted_at"))
        and member["admission"] in ("incomplete", "certifying")
        and not any(
            member.get(key) for key in ("guest_stopped", "guest_repair_pending", "recovery_certifying", "replaced")
        )
    )


def repeats_guest_admission(manager, member, now):
    """The timer repeats such a pass later and later, as it does for a container without a guest."""
    from .compute_admission import awaiting_commit

    return waits_for_admission(member) and not awaiting_commit(manager, member, now)


KEEP_PASS_S = 600


def commit_recovery(manager, worker, row):
    """Admit a restarted machine after a pass that is complete. A fault of the service or of the network keeps the pass
    for the next visit: it took minutes. The same for a first start that only this visit was missing for."""
    from .compute_admission import FAILURES, commit, unavailable, unfinished
    from .compute_errors import reason_of
    from .compute_session import Restarted

    member = row["compute"]
    first_pass = (
        member.get("usable_at")
        and member.get("usable_revision") == member.get("admission_revision", 0)
        and member.get("checks_completed_at", 0) >= member["usable_at"]
        and member.get("admission") == "certifying"
        and not member.get("admitted_at")
        and (member.get("refusal") or {}).get("at", 0) < member["checks_completed_at"]
    )
    if not first_pass and not member.get("recovery_certifying") and not unfinished(row, worker, alone=True):
        return
    if not 0 <= time.time() - member.get("checks_completed_at", 0) < KEEP_PASS_S:
        # The timer ended right after the pass, for example with the PC. The next visit starts another pass.
        if member.pop("recovery_certifying", None):
            manager._store(worker, row)
        return
    try:
        admitted = commit(manager, worker, row)
        if admitted["compute"].get("admission") == "admitted":
            from .compute_hooks import run

            run(manager, "after_up", worker, wait=False)
    except FAILURES as exc:
        # A machine that is down or restarted again needs another pass, and that one starts it.
        down = isinstance(exc, Restarted) or reason_of(exc) == "guest_unavailable"
        if not unavailable(exc) or down:
            current = manager.record(worker)
            if current and current["compute"].pop("recovery_certifying", None):
                manager._store(worker, current)
        raise


def readmit(manager, worker, row):
    """Admit a restarted machine again. This visit commits it after its tick (recovery_certifying). `restart` stays
    until then, so a pass that fails or ends early is repeated by a later visit."""
    from .compute_admission import FAILURES, admit, record_failure, unavailable
    from .compute_maintenance import long_work

    member = row["compute"]
    step("the machine restarted; admitting it again", repairing=True)
    try:
        with long_work():
            admitted = admit(manager, worker, row)
        if admitted:
            member["recovery_certifying"] = True
            manager._store(worker, row)
    except FAILURES as exc:
        record_failure(manager, worker, row, exc)
        if unavailable(exc):
            busy_tick(manager, worker, row)
        raise


def reap_running(manager, worker, *, dry_run):
    """Check the original grant under the handle lock before requesting retirement."""
    from .compute_admission import authority_check, shorten_grant

    with operation(manager, worker, action="retirement check"):
        row = manager.record(worker)
        if row is None:
            return False
        check_row(manager, worker, row)
        if row.get("state") != "running":
            return row.get("state") == "cleanup_pending" or undispatched(row)
        if not row["compute"].get("checkpoint_required") and not grant_ended(row):
            return False
        with authority_check(manager, worker, row):
            _, status = proof(manager, worker, row)
            # A stop can last minutes, and the machine comes back with its files: the rule of the timer applies.
            if has_ended(manager, worker, row, status.get("phase")):
                if not dry_run:
                    retire_ended(manager, worker, row)
                return True
            deadline = grant_deadline(manager, row)
        if "admission" in row["compute"]:
            shorten_grant(manager, worker, row, deadline)  # The stored end can be older than this answer.
        local(manager, worker, row)
        if not confirmed_expiry(row, deadline):
            return False
        if not dry_run:
            retire_ended(manager, worker, row)
        return True


def projection(
    home,
    worker,
    row,
    *,
    launcher=None,
    timer_state=None,
    holder_profile=None,
    living=None,
    setting=None,
    names=None,
    waiting=None,
    folder=None,
    off=None,
    clone_lookup=None,
):
    """One lease for a report. What is the same for all leases of the home can be given: a list reads it once.

    `names`: `env_names`. A file that is not among them is not looked for. `folder`: the resolved home as text. `off`:
    whether the connections are switched off."""
    from .compute_admission import unfinished
    from .compute_maintenance import held, publication_notice, waiting_launcher
    from .compute_platform import shown_routes
    from .compute_platform import warnings as route_warnings
    from .compute_session import alias_of
    from .slot_holders import holder as slot_holder
    from .slot_holders import lease_holds_slot

    out = result(home, worker, launcher=launcher, profile=folder)
    if row["compute"].get("reservation") and lease_holds_slot(home, worker, row):
        out["holder"] = slot_holder(home, worker, "draft", profile=holder_profile)
    if other_build(row):
        out.update(
            name=alias_of(row["compute"]), condition="other build", reason="lease_from_other_build", next_argv=None
        )
        return out
    out.update(name=alias_of(row["compute"]), condition=compute_machine.condition(row))
    out.update(lease_class="draft", observed_at=utc(time.time()))
    if ident := spare(row["compute"]):
        out["spare_of"] = ident  # Made by `compute up --count` and not given out: it ends soon.
    prefix = out["next_argv"][:-1]
    member = row["compute"]
    from . import compute_tls

    out["tls"] = compute_tls.report(member)
    if route := member.get("guest_route"):
        out["guest_route"] = {**route, "since": utc(route["since"])}
    if member.get("usable_at"):
        start = row.get("create_at") or row.get("created") or member["usable_at"]
        out["usable_seconds"] = max(0, round(member["usable_at"] - start, 2))
        out["ready_seconds"] = max(0, round(member["ready_at"] - start, 2)) if member.get("ready_at") else None
        out["usable_at"] = utc(member["usable_at"])
        if member.get("ready_at"):
            out["ready_at"] = utc(member["ready_at"])
    out["guest_name"] = (member.get("uml_identity") or {}).get("name") if "guest_options" in member else None
    if "guest_options" in member:
        out["ssh_target"] = "guest"
        out["guest_network"] = member.get("guest_net")
        out["guest_engine"] = member.get("guest_engine")
        if out["guest_engine"] in {"smp", "one", "qemu"}:
            out["engine_fallback"] = {"preferred": "inproc", "selected": out["guest_engine"]}
        for name in ("host_setup", "host_route", "guest_fetch", "guest_fetch_failed"):
            if name in member:
                out[name] = member[name]
    if "ttl_seconds" in member and isinstance(member.get("grant"), (int, float)):
        deadline = member["grant"]
        if "deadline_warnings" in member:
            out["deadline_warnings"] = member["deadline_warnings"]
        now = time.time()
        from .compute_warning import measurement

        if seen := measurement(member, now):
            out["unsaved"] = seen
        out.update(row_lifetime(row, member["grant"], now))
        out["lifetime"] = lifetime_text(row, deadline, now)
        if (until := promised(row)) is not None and until > service_time(now):
            setting = setting or profile_lead(home)
            out.update(pause_window(home, worker, row, member["grant"], now, living, setting))
            out["kept_until"] = "until turned off" if until == FOREVER else clock_text(until)
        if warning := expiry_warning(row, deadline, now, worker):
            out["warning"] = warning
        if text := damaged_keep(row, out["name"] or worker):
            out["warning"] = " ".join(filter(None, (out.get("warning"), text)))
    now = time.time()
    if isinstance(row.get("create_at"), (int, float)):
        out["age_seconds"] = max(0, int(now - row["create_at"]))
        if isinstance(since := compute_machine.platform_start(row), (int, float)):
            out["platform_up_seconds"] = max(0, int(now - since))
    if "ttl_seconds" in member and (text := (setting or profile_lead(home))[1]):
        out["warning"] = " ".join(filter(None, (out.get("warning"), text)))
    if quiet_deadline(member) > service_time(now):
        out["quiet_until"] = utc(member["quiet_until"])
        out["warning"] = " ".join(
            filter(
                None,
                (
                    out.get("warning"),
                    f"Quiet until {out['quiet_until']}. Machine visits pause and lease renewal continues.",
                    "The guest probe drain is unconfirmed. Repeat compute quiet to confirm it."
                    if member.get("probe_quiet_pending")
                    else "",
                ),
            )
        )
    from . import lease_space

    if (names is None or worker + lease_space.MARK in names) and lease_space.marker(home, worker).exists():
        out["warning"] = " ".join(
            filter(
                None, (out.get("warning"), "The PC could not record a lease renewal. Check the lease journal volume.")
            )
        )
    if warning := compute_machine.uptime_warning(row, now):
        out["warning"] = " ".join(filter(None, (out.get("warning"), warning)))
    out.update(machine=compute_machine.report(member, now), restarted=compute_machine.restarts(member))
    from . import compute_download, compute_fitness, compute_network

    if download := compute_download.latest(member, now, compute_fitness.boot_of(member, now)):
        out["download"] = download
    if day := compute_network.day_report(member, now):
        out["network_day"] = day
    if (fault := compute_fitness.verdict(member, now)) and not member.get("replacement_old"):
        from .compute_replace_plan import notice

        out["unfit"] = fault
        out["warning"] = " ".join(filter(None, (out.get("warning"), notice(alias_of(member) or worker, fault))))
    if member.get("shares"):
        from .compute_share import views

        out["shares"] = views(member) or None
    if member.get("group"):
        from .compute_group import view

        out["group"] = view(member)
    if timer_state is None:
        from .compute_autostart import state as timer_state

    out["autostart"] = timer_state(home)
    out["direct_tailnet"] = {"state": "off"}
    if member.get("direct_tailnet"):
        from .direct_tailnet import report as road_report

        out["direct_tailnet"] = road_report(row)
    out["routes"] = shown_routes(member)
    if member.get("replaced") and compute_machine.condition(row) == "new disk":
        from .compute_admission import replaced_error

        out["warning"] = " ".join(filter(None, (str(replaced_error(member)), out.get("warning"))))
    if compute_switch.is_off(home) if off is None else off:
        out["warning"] = " ".join(filter(None, (out.get("warning"), compute_switch.TEXT)))
    from .compute_replace_plan import clone_notice

    if message := clone_notice(home / ".dot_bridge" / "env", member, clone_lookup):
        out["warning"] = " ".join(filter(None, (out.get("warning"), message)))
    if row.get("state") == "running" and (message := publication_notice(row, waiting=waiting or waiting_launcher)):
        out["timer_publication"] = message
        out["warning"] = " ".join(filter(None, (out.get("warning"), message)))
    elif text := held(home, row, out["name"] or worker) or unfinished(row, out["name"] or worker):
        out["warning"] = " ".join(filter(None, (out.get("warning"), text)))
    for finding in compute_tls.findings(member, out["name"] or worker):
        out["warning"] = " ".join(filter(None, (out.get("warning"), finding["text"])))
    if found := [*compute_machine.warnings(out["machine"], out["name"] or worker), *route_warnings(member, now)]:
        out["warning"] = " ".join(filter(None, (out.get("warning"), *found)))
    if (names is None or worker + NOTE in names) and (
        work := holder(home / ".dot_bridge" / "env" / (worker + ".lock"))
    ):
        out["work"] = {**work, "since": utc(work["since"])}
    if member.get("replacement_old"):
        from .compute_replace_old import status as old_status

        out.update(old_status(member))
        out["warning"] = " ".join(filter(None, (out.get("warning"), out["old_notice"])))
    if member.get("pc_hooks"):
        from .compute_hooks import warnings

        if notes := warnings(member):
            out["warning"] = " ".join(filter(None, (out.get("warning"), *notes)))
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


NEIGHBOUR = (
    "The list of the computers of this account came in part, for example because another machine of the account "
    "restarts. That is no fault of this machine."
)


def status_observation(manager, worker, row, notes=None):
    """`notes` gets what is worth knowing and no fault of this machine."""
    from . import compute_session
    from .compute_admission import (
        FAILURES,
        AdmissionEvidence,
        observation_failure,
        recent,
    )

    member = row["compute"]
    failures = []
    grant = partial = None
    try:
        proof(manager, worker, row, running=True)
    except InventoryReadError as exc:
        partial = exc
    except FAILURES as exc:
        failures.append(exc)
    if not failures:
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
    if partial and failure is None:
        # The machine itself answered. Its last whole proof stands for the list, as long as it does for a login.
        if of_the_moment(partial) and recent(member, worker, time.time(), time.monotonic()):
            if notes is not None:
                notes.append(NEIGHBOUR)
        else:
            failure = partial
    evidence = AdmissionEvidence.partial(member, grant, failure)
    current, _ = evidence.commit_read(manager, worker, row)
    if failure and not current["compute"].get("replaced"):
        raise failure
    return current


def admission_status(manager, worker, row):
    from .compute_admission import derive
    from .compute_host import observe_processes

    notes = []
    out = derive(manager, worker, status_observation(manager, worker, row, notes))
    if notes:
        out["warning"] = " ".join(filter(None, (out.get("warning"), *notes)))
    observe_processes(manager, row, out)
    return out


def settled_status(manager, worker, row):
    """A login or the timer can store something under a status read. That says nothing about the machine: read again."""
    from .compute_draft import LeaseRowChanged

    for attempt in range(ROW_CHANGE_TRIES):
        try:
            return admission_status(manager, worker, row)
        except LeaseRowChanged:
            row = manager.record(worker)
            if attempt + 1 == ROW_CHANGE_TRIES or row is None or row.get("state") != "running":
                raise


LEASE_BUSY_RETRY_S = 15


ACTION_WORK = {"checkpoint": "output copy", "down": "retirement", "reap": "retirement"}
COPY_LOSS = {
    "guest_deleted": "the service had already deleted the machine",
    "environment_deleted": "the service had already deleted the machine",
    "environment_stopped": "the service had already stopped the machine",
    "environment_replaced": "the platform replaced the machine and its files could not be read",
    "new_disk": "the machine came back with a new, empty disk",
    "lease_workspace_empty": "the platform replaced the machine and its workspace is empty",
    "skipped_by_user": "you asked for no copy",
}


def copy_loss_text(receipt):
    """Say plainly that the end of a lease lost files, why, and what is left."""
    reason = receipt.get("reason")
    kept = (receipt.get("last_verified") or {}).get("path")
    text = f"No final copy of the outputs: {COPY_LOSS.get(reason, reason)}."
    return text + (f" The last verified copy is {kept}." if kept else " No earlier copy exists.")


def retired_report(manager, worker, retired):
    out = result(manager.home, worker, state="released", reason="lease_reconciled")
    out["checkpoint"] = retired.get("checkpoint")
    out["retirement"] = {"phase": retired.get("phase"), "lease_absent": manager.record(worker) is None}
    if loss := retired.get("incomplete_copy"):
        out["retirement"]["incomplete_copy"] = loss
        out["detail"] = redact_text(copy_loss_text(loss))[:400]
    if retired.get("left_alone"):
        out["detail"] = " ".join(filter(None, [out.get("detail"), retired["left_alone"]]))
    return out


STATUS_TIMES = (
    "observed_at",
    "allocated_at",
    "requested_expires_at",
    "service_expires_at",
    "expires_at",
    "kept_until",
    "quiet_until",
)


def command(manager, action, worker, *, dry_run=False, visible=None, skip_copy=False, saved_source=None):
    observed_spec = []
    report, code = _command(manager, action, worker, dry_run, visible, skip_copy, saved_source, observed_spec)
    if action == "status":
        # Not in `projection`: `compute top` reads it for each lease and loads nothing of the guest.
        from .compute_guest import ANOTHER_VERSION, of_another_version

        row = manager.record(report.get("handle") or worker) or {}
        if row.get("state") == "running" and of_another_version(row.get("compute") or {}):
            report["warning"] = " ".join(filter(None, (report.get("warning"), ANOTHER_VERSION)))
        text = profile_lead(manager.home)[1] if report.get("service_expires_at") else None
        if text and text not in (report.get("warning") or ""):
            report["warning"] = " ".join(filter(None, (report.get("warning"), text)))
        if report.get("ends_if_pc_off_at"):
            # The live read can have found another end than the stored record has.
            handle = report["handle"]
            grant = timestamp(report["service_expires_at"])
            for key in ("ends_if_pc_off_at", "least_left_seconds", "least_left_reason"):
                report.pop(key, None)
            if row := manager.record(handle):
                report.update(pause_window(manager.home, handle, row, grant, time.time()))
            report.update(pause_summary([report], report.get("name") or worker))
        if observed_spec:
            from .compute_spec import differs

            saved = observed_spec[0]
            report["machine_spec"] = dict(source=saved["source"], sha256=saved["sha256"], differs=differs(saved))
        for key in STATUS_TIMES:
            value = report.get(key)
            if isinstance(value, str) and value.endswith("Z"):
                # Extreme UTC dates can fall outside the local calendar on this PC.
                with suppress(ValueError, OverflowError, OSError):
                    report[key + "_local"] = datetime.fromisoformat(value).astimezone().isoformat()
    return report, code


def _command(manager, action, worker, dry_run, visible, skip_copy, saved_source, observed_spec=None):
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
                row.get("state") == "cleanup_pending"
                or undispatched(row)
                or reply_lost(row)
                or row["compute"].get("checkpoint_required")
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
            from . import compute_revive

            state = {"status": "observed", "checkpoint": "refused"}.get(action, "released")
            out.update(state=state, reason=NO_ACTIVE_RECORD)
            if action == "status" and compute_revive.status(manager, worker, out):
                return out, 1
            if action == "down" and (code := compute_revive.down(manager, worker, out)):
                return out, code
            # The lease timer can have given up a start without an answer before anybody asked.
            with suppress(OSError, ValueError, TypeError, AttributeError):  # A damaged receipt changes nothing.
                until = (manager.released_status(worker) or {}).get("unseen_until", 0)
                if until > time.time():
                    out["detail"] = unseen_text(until)
            return out, int(action == "checkpoint")
        check_row(manager, worker, row)
        out = projection(manager.home, worker, row)
        if action == "status" and observed_spec is not None and (saved := row["compute"].get("machine_spec")):
            observed_spec.append(saved)
        if action == "status" and out.get("quiet_until"):
            out["reason"] = "lease_quiet"
            return out, 0
        if action in ("checkpoint", "down"):
            if action == "down":
                # Said first: a repair or copy that runs now sees it at its next step and gives the lease free.
                request_retirement(manager, worker, skip_copy, saved_source=saved_source)
            work = operation(manager, worker, action=ACTION_WORK[action])
            if action == "down":
                from .compute_draft import side_lock

                work = compute_record.before_the_timer(
                    work,
                    side_lock(manager, worker, "first", 0),
                    lambda text: print(f"dot_bridge compute down: {text}", file=sys.stderr, flush=True),
                )
            with warn_during_command(manager, worker), work:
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
                out = projection(manager.home, worker, row)
                retired = manager._stop(worker, row)
                return retired_report(manager, worker, retired), 0
        if action == "reap":
            if row.get("state") != "cleanup_pending" and not undispatched(row) and not create_unconfirmed(row):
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
                return retired_report(manager, worker, receipt.get("receipt") or {}), 0
            out.update(state="pending", reason="cleanup_pending")
            return out, 1
        if row.get("state") != "running":
            if (
                out["state"] == "pending"
                and row["compute"].get("checkpoint_required")
                and not row["compute"].get("final_copy")
            ):
                from .compute_draft import retirement_proof

                _, status = retirement_proof(manager, worker, row)
                if status.get("phase") == "deleted":
                    out["reason"] = "unrecovered_output"
            return out, int(out["state"] == "pending")
        if row["compute"].get("replaced"):
            # A recorded replacement is projected as is, before any authority read, on every repeat.
            from .compute_admission import derive

            out = derive(manager, worker, row)
            return out, 1
        if row["compute"].get("admission") in ("admitted", "certifying", "incomplete"):
            try:
                out = settled_status(manager, worker, row)
            except FAILURES as exc:
                if (out.get("work") or {}).get("repairing") and getattr(exc, "code", None) in REPAIRED:
                    return repair_report(manager, worker, out, exc), 1
                raise
            if out["reason"] == "lease_restarted" and (out.get("work") or {}).get("repairing"):
                return repair_report(manager, worker, out, out["detail"]), 1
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
            out.update(row_lifetime(row, grant, time.time()))
            out["lifetime"] = lifetime_text(row, grant, time.time())
            out.pop("warning", None)
            if warning := expiry_warning(row, grant, time.time(), worker):
                out["warning"] = warning
            if is_kept(row, time.time()):
                out["short_grant"] = False
            # The timer renews a lease with an admission. An older one ends with the grant that it has.
            short = out["short_grant"] and "admission" not in row["compute"]
            if short or out["remaining_seconds"] <= checkpoint_margin(row):
                out.update(state="degraded", reason="short_grant" if short else "checkpoint_due")
                out["next_argv"] = out["next_argv"][:-2] + ["checkpoint", worker]
                return out, 1
        else:
            out["expires_at"] = out["service_expires_at"]
            out["remaining_seconds"] = max(0, math.floor(grant - time.time()))
            if row.get("create_at") is not None:
                out["allocated_at"] = utc(row["create_at"])
        return out, 0
    except Timeout as exc:
        # Another repair, copy or retirement of this lease runs (CMP-19). That is contention, not an unverified
        # environment: report it as transient and name the holder.
        work = getattr(exc, "work", None)
        out.update(
            state="pending",
            reason="lease_busy",
            detail=f"The lease is busy: {describe(work)}. Retry shortly.",
            error_class="transient",
            retry_after_s=LEASE_BUSY_RETRY_S,
            cleanup_wait=action in ("down", "reap"),
        )
        return out, 1
    except (BridgeError, OSError, ValueError, OverflowError, KeyError, TypeError) as exc:
        live = action == "status" and isinstance(row, dict) and row.get("state") == "running" and not other_build(row)
        out.update(
            # A status read of a live, allocated lease reports it degraded with the cause, never refused (CMP-23).
            state="pending" if out["recovery_argv"] else "degraded" if live else "refused",
            reason=getattr(exc, "code", "environment_unverified"),
            detail=redact_text(str(exc))[:400] if isinstance(exc, BridgeError) else told(exc, name=worker),
            error_class=classify_failure(exc).value,
            cleanup_wait=getattr(exc, "details", {}).get("cleanup_wait", False),
        )
        if words := getattr(exc, "details", {}).get("retirement_next"):
            out["next_argv"] = out["next_argv"][:-2] + words
            return out, 1
        if out["reason"] == "saved_job_changed":
            out["next_argv"] = out["next_argv"][:-2] + ["down", worker, "--save"]
            return out, 1
        if out["reason"] == "ssh_command_active":
            # After commit the saved inventory is durable. A new save
            # requires a running lease and cannot resume cleanup.
            if row and row.get("state") == "cleanup_pending":
                out["state"] = "pending"
                saved_source = None
            out["next_argv"] = (
                out["next_argv"][:-2] + ["down", worker] + (["--save"] if saved_source else []) + ["--yes"]
            )
            return out, 1
        if out["reason"] == "lease_writer_active":
            out["next_argv"] = out["next_argv"][:-2] + ["down", worker] + (["--save"] if saved_source else [])
            return out, 1
        if out["reason"] == "saved_discard_unconfirmed":
            out.update(state="pending", changed_paths=exc.details["changed_paths"])
            return out, 1
        if out["reason"] in ("saved_source_changed", "saved_source_unverified"):
            out.update(state="refused", changed_paths=exc.details["changed_paths"])
            step = (
                ["replace", exc.details["replacement_target"], *(["--end-old"] if exc.details.get("end_old") else [])]
                if exc.details.get("replacement_target")
                else ["save", worker]
            )
            out["next_argv"] = out["next_argv"][:-2] + step
            return out, 1
        if out["reason"] == "lease_restarted":
            out["next_argv"] = out["next_argv"][:-2] + ["up", "--resume", worker]
        if (
            action in ("down", "reap")
            and not out["cleanup_wait"]
            and isinstance(row, dict)
            and copy_failed(manager, worker)
        ):
            out["detail"] += (
                f" To end the lease without a final copy of its outputs, run dot_bridge compute down {worker} --skip-copy."
            )
        return out, 1


def request_retirement(manager, worker, skip_copy, *, saved_source=None):
    """The owner ends this lease. From now on others read `closing` in list and top, and the feed says it once."""
    from .compute_writers import activity
    from contextlib import nullcontext

    current = manager.record(worker)
    inspect = current and current.get("state") == "running"
    with (
        activity(
            manager,
            worker,
            "inspection",
            allow_ssh_loss=isinstance(saved_source, dict) and saved_source.get("allow_ssh_loss") is True,
        )
        if inspect
        else nullcontext()
    ):
        _commit_retirement(manager, worker, skip_copy, saved_source)


def _commit_retirement(manager, worker, skip_copy, saved_source):
    from .compute_draft import state
    from .compute_session import alias_of
    from .events import publish

    with state(manager, worker):
        row = manager.record(worker)
        if row is None:
            return
        from .compute_writers import begin_cleanup, may_end_sessions, require_idle

        check_row(manager, worker, row)
        require_idle(manager, worker)
        member = row["compute"]
        from .compute_replace import unfinished_winner

        if not skip_copy and (detail := unfinished_winner(member, worker)):
            raise BridgeError(detail, code="replacement_pending")
        if not skip_copy and member.get("replacement_source_claim"):
            from .compute_replace_plan import unknown_receipt

            raise BridgeError(unknown_receipt(worker), code="replacement_pending")
        if member.get("replacement_access") and (
            (saved_source or member.get("saved_source") or {}).get("replacement") or {}
        ).get("id") != member.get("replacement_retire"):
            raise BridgeError(
                f"External access handover is pending. Resume dot_bridge compute replace {member['replacement_access']}.",
                code="replacement_pending",
            )
        if saved_source is not None:
            # A replacement looks at the jobs again right before the discard. Its receipt carries no job number.
            if (
                isinstance(saved_source, dict)
                and "replacement" not in saved_source
                and row["compute"].get("job_generation") != saved_source.get("job_generation")
            ):
                raise BridgeError(
                    f"A job start followed the save inventory. The lease stays open. Repeat dot_bridge compute down {worker} --save.",
                    code="saved_job_changed",
                )
            require(
                row.get("state") == "running" or row["compute"].get("saved_source") == saved_source,
                "Another retirement is in progress.",
            )
            row["compute"]["saved_source"] = saved_source
        told = row.get("state") != "running" and "closing" in row["compute"]
        if row.get("state") == "running":
            local(manager, worker, row)
            if "admission" not in row["compute"]:
                row["compute"]["checkpoint_required"] = True
            begin_cleanup(row)
        elif may_end_sessions(row):
            row["compute"]["allow_ssh_loss"] = True
        if saved_source and "replacement" in saved_source:
            from .compute_draft import REPLACEMENT_RETIREMENT

            # Older cleanup paths cannot recheck the replacement disk after a process exit.
            row["compute"]["schema"] = REPLACEMENT_RETIREMENT
        if skip_copy:
            row["compute"]["skip_final_copy"] = True
        if not told:
            row["compute"]["closing"] = {"at": time.time()}
        manager._store(worker, row)
        if not told:
            publish(manager.home, "lease.closing", alias_of(row["compute"]) or worker)


def copy_failed(manager, worker):
    """The retirement stands still at the final copy: nothing was discarded yet."""
    try:
        row = manager.record(worker)
    except BridgeError:
        return False
    return bool(
        row
        and row.get("state") == "cleanup_pending"
        and isinstance(row.get("compute"), dict)
        and row["compute"].get("final_copy") is False
        and not row["compute"].get("incomplete_copy")
        and not row.get("discard_ack")
    )


CHECK_WORK = "lease check by the timer"
ADMISSION_WORK = "admission"
# Failures of a machine check that a running repair is about to end.
REPAIRED = ("environment_unverified", "lease_restarted")


def repair_report(manager, worker, out, cause):
    from .compute_admission import prefix

    work = out["work"]
    now = f", now: {work['step']}" if work.get("step") else ""
    out.update(
        state="pending",
        reason="lease_repairing",
        detail=f"The lease is being repaired: {work['action']} (process {work['pid']}) since {work['since']}{now}. "
        f"Cause: {redact_text(str(cause))[:200]}",
        error_class="transient",
        retry_after_s=LEASE_BUSY_RETRY_S,
        next_argv=prefix(manager) + ["up", "--resume", worker],
    )
    return out


def down(manager, worker, progress, *, skip_copy=False, saved_source=None):
    """Wait only for confirmed deletion to propagate. Revalidate ownership on every poll."""
    from .compute_replace import only_copy

    if not (saved_source or {}).get("replacement") and not skip_copy and (text := only_copy(manager, worker)):
        from .compute_unsaved import UNSAVED, refusal

        return refusal(manager, None, worker, UNSAVED, text, "list")
    deadline = time.monotonic() + 360
    progress("Checkpointing and retiring the compute lease.")
    options = {"skip_copy": True} if skip_copy else {}
    if saved_source is not None:
        options["saved_source"] = saved_source
    report, code = command(manager, "down", worker, **options)
    action = "down"
    while code and report.get("cleanup_wait") and time.monotonic() < deadline:
        progress(report["detail"])
        time.sleep(min(report.get("retry_after_s") or 5, max(0, deadline - time.monotonic())))
        # Lock contention before retirement started repeats down; afterwards reap continues it.
        if report.get("reason") != "lease_busy":
            action = "reap"
        report, code = command(manager, action, report["handle"] or worker, **(options if action == "down" else {}))
    if code:
        from .compute_maintenance import ensure_for_leases

        ensure_for_leases(manager)  # It completes a retirement that could not end now.
    elif saved_source is None:
        from .compute_replace import after_end

        after_end(manager, report.get("handle") or worker, progress)
    return report, code
