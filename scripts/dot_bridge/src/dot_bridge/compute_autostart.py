# SPDX-License-Identifier: 0BSD
"""The lease timer comes back after a sign-in and after a crash, without a command.

The user's scheduler runs a check at every sign-in and every five minutes (user_scheduler, as for the gateway). The
check starts the timer if it is missing. The first `compute up` on the command line registers it and says so first. It
is removed with the last lease. A user who turned it off is never asked again and never finds it back."""

import json
import logging
import os
import subprocess
import sys

from filelock import Timeout

from .profile_locks import FileLock
from .profile_paths import make_directory, private_opener
from .fileio import read_shared_bytes
from . import user_scheduler as scheduler
from .errors import BridgeError, ValidationError
from .install_mcp import launcher_command

ON, OFF, NONE = "registered", "off", "not_registered"
OUTDATED = "outdated"  # Registered by another installation, whose check does nothing here. compute up repairs it.
LOCK_WAIT_S = 60
FAILURES = (BridgeError, OSError, ValueError, Timeout)


def registration(*args, **kwargs):
    from .autostart import registration as register

    return register(*args, **kwargs)


def folder(home):
    return home / ".dot_bridge" / "env"


def mark(home):
    """The user's no, for good. Only `compute autostart enable` removes it."""
    return folder(home) / "autostart.off"


def lock(home):
    """One change of the registration at a time. The lease map is read again under it, so a new lease and the end of
    the last one cannot cross."""
    make_directory(folder(home), parents=True, exist_ok=True)
    return FileLock(str(folder(home) / "autostart.lock"), timeout=LOCK_WAIT_S)


def receipt(home):
    name = scheduler.user_id(home.resolve(), scheduler.LEASES)
    return scheduler.state_dir(name) / "receipt.json"


def state(home, *, strict=False):
    """For the reports, from the files of this PC. `compute autostart status` asks the scheduler itself."""
    if mark(home).exists():
        return OFF
    try:
        saved = json.loads(read_shared_bytes(receipt(home)))
    except FileNotFoundError:
        return NONE
    except (OSError, ValueError):
        if strict:
            raise
        return OUTDATED
    # The check trusts only the command that registered it. Another installation has to register itself.
    from . import autostart

    return ON if saved.get("launcher") == str(autostart.installed_command().absolute()) else OUTDATED


def leases(home):
    """The leases that the timer looks after."""
    from .compute_maintenance import Visits
    from .env_access import Environments

    return Visits(lambda: Environments(home, None, None)).leases()


def ended(home):
    """Machines whose lease ended, as long as the timer still has to look at them."""
    from .compute_revive import entries

    return entries(home, strict=True)


class Leases:
    """What the shared registration has to know about the lease timer."""

    kind, label = scheduler.LEASES, "compute autostart"

    @staticmethod
    def matches(saved, spec):
        # An update can move Python, and the scheduler can lack a variable of the terminal. Neither makes it another
        # profile or another program, and a refusal would leave the leases alone until the next compute up.
        return bool(saved) and all(saved.get(key) == spec[key] for key in ("name", "home", "launcher"))

    @staticmethod
    def check(home, launcher):
        from .compute_maintenance import ensure

        found = leases(home)
        if not found and not ended(home):
            return {"leases": 0, **settle(home)}
        return {"leases": len(found), "timer": ensure(home, found), "autostart": ON}

    @staticmethod
    def require_ready(home, launcher):
        spec = scheduler.settings(home.resolve(), launcher, Leases.kind)
        if not launcher.is_file():
            raise ValidationError(f"There is no installed command at {launcher}.")
        if sys.platform == "win32" and not os.path.isfile(spec["python"]):
            raise ValidationError(
                f"{spec['python']} is missing, and another Python would open a window at every check."
            )
        if sys.platform.startswith("linux"):
            try:
                session = scheduler.run(["systemctl", "--user", "show-environment"], check=False).returncode == 0
            except (OSError, subprocess.SubprocessError):
                session = False
            if not session:
                raise ValidationError("This computer has no systemd session for your user.")


def hint(home, action):
    return f'{launcher_command()} --codex-home "{home}" compute autostart {action}'


def announcement(home, plan):
    """Said before anything is registered."""
    entry = {"win32": "scheduled task", "darwin": "launch agent"}.get(sys.platform, "systemd user timer")
    linger = "" if entry != "systemd user timer" else " After a sign-out it runs only with loginctl enable-linger."
    return (
        f"The lease timer renews your leases and copies their outputs. So that it comes back by itself after a sign-in "
        f"and after a crash, your user account gets the {entry} {plan['name']}. It checks the timer every 5 minutes, "
        f"opens no window, needs no administrator, and goes away with the last lease.{linger} Turn it off for good: "
        f"{hint(home, 'disable')}"
    )


def register(home, say, *, off=False):
    """`compute up`: after the lease exists. Never fails the start. Returns the state for the report."""
    try:
        if off:
            disable(home)
            count = len(leases(home))
            say(
                f"Lease timer autostart is off for this whole profile, not for this machine alone. After a sign-in or "
                f"a crash, nothing renews its {count} machine{'s' * (count != 1)} until you run a compute command. "
                f"To turn it on again, run {hint(home, 'enable')}."
            )
            return state(home)
        with lock(home):
            if state(home) == OFF:
                say(
                    f"Lease timer autostart is off. To restart it automatically after sign-in or a crash, run {hint(home, 'enable')}."
                )
                return OFF
            from . import autostart

            Leases.require_ready(home, autostart.installed_command().absolute())
            plan = registration(home, "enable", dry_run=True, service=Leases)
            if not plan["registered"] or plan["drift"]:
                say(announcement(home, plan))
                registration(home, "enable", service=Leases)
        return ON
    except FAILURES as exc:
        say(
            f"The lease timer does not come back by itself after a sign-in: {' '.join(str(exc).split())} Any compute "
            "up, keep, extend or ssh command starts it again."
        )
        return state(home)


def settle(home):
    """After the end of a lease: remove the registration if no lease is left."""
    if not receipt(home).exists():
        return {"autostart": state(home)}
    with lock(home):
        if not leases(home) and not ended(home):
            registration(home, "disable", service=Leases)
    return {"autostart": state(home)}


def settle_quietly(home):
    """For the timer and `compute down`. The next check tries again."""
    try:
        settle(home)
    except FAILURES:
        pass


def disable(home):
    """For good: no later `compute up` registers it again."""
    with lock(home):
        with open(mark(home), "w", encoding="utf8", opener=private_opener) as stream:
            stream.write("Turned off by the user. compute autostart enable turns it on again.\n")
        if receipt(home).exists():
            registration(home, "disable", service=Leases)


def log(home, text):
    """The scheduler runs the check without a terminal. So the log of the profile says what is wrong."""
    from . import rpc_log
    from .diagnostic_state import log_path

    restore = rpc_log.configure(None, log_path(home))
    try:
        logging.getLogger("dot_bridge.compute").warning(text)
    finally:
        if restore:
            restore()


def check(home, dry_run=False):
    """What the scheduler runs. Its receipt can be gone, or name another installation, while the leases of this home
    still need their timer. So it starts the timer then, too, as each compute command does."""
    from .compute_maintenance import ensure

    try:
        out = registration(home, "check", dry_run=dry_run, service=Leases)
        if not out.get("refused") or dry_run:
            return out
        found = leases(home)
        done = {
            "leases": len(found),
            "timer": ensure(home, found) if found or ended(home) else "not_needed",
            "autostart": state(home),
        }
    except FAILURES as exc:
        log(home, f"The scheduled check of the lease timer failed: {' '.join(str(exc).split())}")
        raise
    if done["timer"] == "started":
        done["detail"] = (
            "The check does not have its own registration here, and it started the lease timer all the same. "
            f"Register it again: {hint(home, 'enable')}"
        )
        log(home, done["detail"])
    return done


def timer_health(home):
    """For doctor: whether the leases of this home have the timer that renews them."""
    import time
    from .compute_machine import uptime_warning
    from .compute_maintenance import alive, held, silent, our_timer
    from .compute_session import alias_of

    try:
        rows = leases(home)
        texts = (held(home, row, alias_of(row["compute"]) or worker) for worker, row in rows.items())
        found = {"leases": len(rows), "running": alive(home), "autostart": state(home)}
        from .compute_disturbance import contract_findings

        if findings := contract_findings(rows):
            found["service_drift"] = list(findings.values())
        now = time.time()
        from .compute_fitness import verdict
        from .compute_lifecycle import pause_summary, pause_window, profile_lead
        from .compute_maintenance import living
        from .compute_replace_plan import notice
        from .compute_top import homes

        windows, warnings = [], []
        for place, profile in homes(home).items():
            try:
                profile_rows = rows if place == home else leases(place)
                setting = profile_lead(place) if place == home or profile_rows else None  # Once for all.
                if setting and setting[1]:
                    warnings.append(f"{profile}: {setting[1]}")
                runs = living(place)
                for worker, row in profile_rows.items():
                    grant = row["compute"].get("grant")
                    if isinstance(grant, (float, int)) and row["compute"].get("keep"):
                        windows.append(pause_window(place, worker, row, grant, now, runs, setting))
            except FAILURES as exc:
                found.setdefault("before_pause_errors", {})[profile] = getattr(exc, "code", type(exc).__name__)
        found.update(pause_summary(windows))
        if warnings:
            found["setting_warnings"] = warnings

        if count := sum(row["compute"].get("tls", {}).get("state") == "readable" for row in rows.values()):
            found["readable_tls"] = count
        if unfit := [
            notice(alias_of(row["compute"]) or worker, fault)
            for worker, row in rows.items()
            if not row["compute"].get("replacement_old") and (fault := verdict(row["compute"], now))
        ]:
            found["unfit"] = unfit
        if warnings := [
            f"{alias_of(row['compute']) or worker}: {warning}"
            for worker, row in rows.items()
            if (warning := uptime_warning(row, now))
        ]:
            found["uptime_warnings"] = warnings
        if text := next(filter(None, texts), None):
            found["held"] = text
        elif found["running"] and (problem := silent(home, rows)):
            owner, missing = problem
            names = ", ".join(alias_of(rows[key]["compute"]) or key for key in missing)
            action = (
                f"Run {hint(home, 'check')}."
                if our_timer(owner, home)
                else "Run compute autostart check from the installation that started the timer."
            )
            found["held"] = (
                f"The lease timer has not visited {names} for over 15 minutes. Renewal is unconfirmed. {action}"
            )
        return found
    except FAILURES as exc:  # An unreadable lease map is named by the check of the environments.
        return {"leases": None, "error_code": getattr(exc, "code", type(exc).__name__)}


def stop_timer(home, dry_run, *, expected=None):
    import psutil

    from .compute_maintenance import alive, timer_lock
    from .compute_record import holder

    if not alive(home):
        return {"timer": "already_stopped"}
    owner = holder(timer_lock(home).lock_file) or {}
    try:
        if owner.get("action") == "lease timer":
            process = psutil.Process(owner["pid"])
            words = process.cmdline()
            if words[1:-1] in (
                ["-I", "-m", "dot_bridge.compute_maintenance"],
                ["-m", "dot_bridge.compute_maintenance"],
            ) and os.path.normcase(words[-1]) == os.path.normcase(str(home.resolve())):
                if dry_run:
                    return {"timer": "running", "dry_run": True, "pid": process.pid}
                if expected is not None:
                    from .compute_maintenance import our_timer
                    from .compute_record import note_path
                    from .fileio import read_shared
                    from .worker_plane import _process_start

                    lock_file = timer_lock(home).lock_file
                    birth = json.loads(read_shared(note_path(lock_file))).get("birth")
                    if (
                        owner != expected
                        or not birth
                        or birth != _process_start(process.pid)
                        or not our_timer(owner, home)
                        or holder(lock_file) != owner
                        or not alive(home)
                    ):
                        return {"timer": "running"}
                process.terminate()
                if expected is None:
                    process.wait(15)
                else:
                    # A supervisor can leave a dead child unreaped. Only lock release matters for replacement.
                    with timer_lock(home).acquire(timeout=15):
                        pass
                return {"timer": "stopped", "pid": process.pid}
    except psutil.NoSuchProcess:
        if not alive(home):
            return {"timer": "already_stopped"}
    except psutil.Error as exc:
        raise BridgeError(f"Could not stop the timer of {home}: {exc}", code="lease_busy") from exc
    raise BridgeError(f"Could not verify the running timer of {home}.", code="lease_busy")


def command(home, action, *, dry_run=False, say=lambda text: None):
    """Manage this home's lease timer and its scheduled restart."""
    from .compute_maintenance import alive

    if action == "stop":
        return stop_timer(home, dry_run)
    if action == "check":
        return check(home, dry_run)
    if action == "disable" and not dry_run:
        disable(home)
    if action == "enable" and not dry_run:
        with lock(home):
            mark(home).unlink(missing_ok=True)
        if leases(home):
            register(home, say)
    out = registration(home, "status", service=Leases)
    out.update(
        action=action, dry_run=dry_run, autostart=state(home), leases=len(leases(home)), timer_running=alive(home)
    )
    if out["autostart"] == OUTDATED:
        out["detail"] = "Another installation registered it, so its check does nothing. The next compute up repairs it."
        out["next"] = hint(home, "enable")
    elif out["registered"] or out["autostart"] == OFF:
        out["next"] = hint(home, "enable" if out["autostart"] == OFF else "disable")
    elif out["leases"]:
        out["next"] = hint(home, "enable")
    else:
        out["detail"] = "No lease needs the timer now. The next compute up registers it."
    if action == "enable" and dry_run:
        out["detail"] = announcement(home, out)
    return out
