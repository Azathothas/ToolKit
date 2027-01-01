# SPDX-License-Identifier: 0BSD
"""Actionable faults from the records on this computer."""

import json
import os
import stat
import time
from contextlib import suppress
from pathlib import Path

from . import compute_autostart, compute_machine, compute_tls, compute_top
from .compute_draft import other_build
from .compute_lifecycle import another_machine, utc
from .errors import BridgeError
from .fileio import read_shared

# Human actions also explain why an automatic repair is unavailable.
ACTIONS = {
    "notification_failed": ("Check the on_fault program in config.toml and run it with a sample notification.", None),
    "timer_missing": ("The lease timer is stopped.", ("autostart", "check")),
    "timer_stale": ("The running timer missed its visits.", ("autostart", "check")),
    "autostart_off": ("Automatic timer restart is disabled.", ("autostart", "enable")),
    "ends_soon": ("The grant ends soon. Choose whether to keep the lease or save its outputs.", None),
    "renewal_failed": ("The last renewal failed.", ("extend", "NAME", "--ttl", "1h")),
    "lost": ("Contact was lost. Check the machine and recover its outputs when it returns.", None),
    "new_disk": ("The disk identity changed. Check saved outputs before retiring the machine.", None),
    "lease_unfit": ("The machine failed its fitness checks.", ("replace", "NAME", "--yes")),
    "replaced": ("Another machine has this identity. Verify its owner before reconnecting.", None),
    "start_incomplete": ("Start did not finish.", ("up", "--resume", "NAME")),
    "down_incomplete": ("Retirement did not finish.", ("reap", "NAME")),
    "disk_high": ("Free disk space or move files off the machine.", None),
    "host_disk_high": ("Delete unused files to free space in the host container.", None),
    "disk_filling": ("Stop the growing writer or move its files.", None),
    "memory_high": ("Stop or reduce the largest memory consumer.", None),
    "processes_high": ("End surplus processes on the machine.", None),
    "relay_down": ("The portal relay failed to start.", ("up", "--resume", "NAME")),
    "no_answer": ("The machine missed repeated visits. Check its load and available space.", None),
    "timer_hindered": ("Inspect the reported timer failure and resolve its cause.", None),
    "replacement_old": ("Inspect the old machine and save remaining outputs before retirement.", None),
    "signin_ended": ("Sign in again for this profile.", None),
    "signin_ending": ("Renew this profile's sign-in before its grant needs renewal.", None),
    "traffic_readable": ("Traffic is readable. Configure an encrypted route before sending private data.", None),
    "contract_changed": ("The service answers a renewal in another way than this version expects.", None),
    "publication_deferred": ("Close the programs holding the previous launchers so publication can finish.", None),
}

READ_ERRORS = (BridgeError, OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError)


def issue(place, profile, lease, code, since=None, detail=None):
    action, words = ACTIONS[code]
    argv = None
    if words:
        argv = ["dot_bridge", "--codex-home", str(place), "compute", *(lease if w == "NAME" else w for w in words)]
    return dict(
        profile=profile,
        lease=lease,
        code=code,
        since=utc(since) if isinstance(since, (int, float)) else since,
        text=" ".join(filter(None, (detail, action))),
        cause=detail or action,
        repair_argv=argv,
        repair_changes=bool(argv),
    )


def records(place, errors):
    from .env_access import Environments

    path = place / ".dot_bridge/env/leases.json"
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        mode = None
    if mode is not None and not stat.S_ISREG(mode):
        raise ValueError("The lease registry is not a regular file.")
    return Environments(place, None, None).records(errors=errors)


def lease_faults(place, profile, handle, row, now, running, remarks, *, stale=False, registration=None):
    from .compute_admission import was_admitted

    view = compute_top.machine(
        place, profile, handle, row, now, holder_profile=profile, timer_state=lambda _: registration
    )
    name = view["name"] or handle
    member = row["compute"]
    seen = view["observed_at"]

    def fault(code, since=None, detail=None):
        return issue(place, profile, name, code, since, detail)

    from .compute_lifecycle import is_kept, renewal_target
    from .compute_record import quiet_deadline

    grant = member.get("grant") or 0
    renewing = grant and (is_kept(row, grant) or max(renewal_target(row), quiet_deadline(member)) > grant)
    for warning in view["warnings"]:
        code, text = warning["reason"], warning["text"]
        if code == "timer_silent":
            continue  # Check the process and the recorded visit independently below.
        if code == "ends_soon" and renewing and (running or other_build(row)):
            continue
        if code == "timer_hindered":
            timer = member.get("timer") or {}
            skipped, failed = timer.get("skipped") or {}, timer.get("failed") or {}
            if (skipped.get("reason") == "lease_busy" and skipped.get("at", 0) >= failed.get("at", 0)) or failed.get(
                "passing"
            ):
                remarks.append(dict(profile=profile, lease=name, code=code, text=text))
                continue
        if code in ACTIONS:
            yield fault(code, seen, text)
        else:
            remarks.append(dict(profile=profile, lease=name, code=code, text=text))
    if other_build(row):
        return
    if stale:
        from .compute_maintenance import visit_mark

        yield fault("timer_stale", visit_mark(row, now) or row.get("create_at"))
    events = member.get("event_state") or {}
    failed = (member.get("timer") or {}).get("failed") or {}
    renewal = member.get("renewal") or {}
    refused = "failure_type" in renewal or (
        {"observed_grant", "verified_grant"} <= renewal.keys()
        and renewal["verified_grant"] <= renewal["observed_grant"]
    )
    if (
        (refused and not renewal.get("passing"))
        or events.get("renewal_failed")
        or (failed.get("step") == "renewal" and not failed.get("passing"))
    ):
        yield fault("renewal_failed", failed.get("since") or failed.get("at"))
    if events.get("lost") or member.get("stopped_since"):
        yield fault("lost", member.get("stopped_since"))
    if another_machine(member):
        yield fault("replaced", (member.get("replaced") or {}).get("at"))
    from .env_access import Environments

    closing = row.get("state") == "cleanup_pending" or member.get("closing")
    starting = row.get("state") == "starting" or (member.get("admission") == "incomplete" and not was_admitted(row))
    working = (closing or starting) and Environments(place, None, None).busy(handle)
    if closing and not working:
        yield fault(
            "down_incomplete",
            (member.get("closing") or {}).get("at") if isinstance(member.get("closing"), dict) else None,
        )
    elif starting and not working:
        yield fault("start_incomplete", row.get("create_at"))
    tls = member.get("tls", (member.get("machine") or {}).get("tls", row.get("tls")))
    if tls is not None:
        status = tls.get("state") if isinstance(tls, dict) else tls
        if status is False or status in ("readable", "plaintext", "unencrypted"):
            # A guest that asked for another way is at fault. On the usual way the platform's proxy reads the traffic of
            # every guest, which `look` says once.
            if compute_tls.wish(member) == "warp":
                yield fault("traffic_readable", seen)
            else:
                remarks.append(dict(profile=profile, lease=name, code="traffic_readable", text=name))
        else:
            remarks.append(
                dict(profile=profile, lease=name, code="tls", text=f"Recorded traffic protection: {status}.")
            )


def signin(home, profile, now, needed):
    from .auth import load_auth_file, revoked_sign_in

    if revoked := revoked_sign_in(home):
        return issue(home, profile, None, "signin_ended", revoked.get("since"))
    if needed or (home / "auth.json").exists():
        creds = load_auth_file(home)
        if not creds.refresh_token and (end := creds.claims.exp):
            if end <= now:
                return issue(home, profile, None, "signin_ended", end)
            if end < needed:
                return issue(home, profile, None, "signin_ending")


def local_memory():
    import psutil

    current = psutil.Process()
    username = current.username()
    total = 0
    for process in psutil.process_iter(["name", "username"]):
        try:
            if process.info["username"] != username:
                continue
            if process.pid == os.getpid() or any(
                Path(word).stem == "dot_bridge" or word.startswith("dot_bridge.") for word in process.cmdline()[:5]
            ):
                total += process.memory_info().rss
        except (OSError, psutil.Error):
            continue
    return dict(
        code="local_memory",
        rss_bytes=total,
        text=f"Local bridge processes use {compute_machine.amount(total)} of resident memory.",
    )


def publication():
    from .updater import install_root, replacement_stage, blocking_owners

    root = install_root()
    try:
        pending = json.loads(read_shared(replacement_stage(root) / "pending.json"))
    except FileNotFoundError:
        return None
    if pending.get("blocked") or pending.get("status") == "publication_deferred":
        return issue(
            None, None, None, "publication_deferred", detail=", ".join(blocking_owners(root)) or pending.get("message")
        )


def confirmed_silence(home, problem, rows):
    """Health observations share the fault journal. Only ensure can request a restart."""
    from . import compute_notify as notify
    from .compute_maintenance import visit_mark

    path = notify.path(home, "fault-transitions.json")
    if not problem and not path.exists():
        return set()
    with notify.journal_lock(home):
        data = notify.journal(home)
        prior = data.get("silence", {})
        if not problem:
            if "silence" in data:
                del data["silence"]
                notify.save(path, data)
            return set()
        owner, missing = problem
        identity = [owner["pid"], owner["since"]]
        now, wall = time.monotonic(), time.time()
        elapsed = now - prior.get("check", now)
        continuous = 0 <= elapsed <= 600 and abs(wall - prior.get("wall", wall) - elapsed) < 240
        previous = prior.get("observed", {}) if prior.get("owner") == identity and continuous else {}
        observed = {}
        for worker in missing:
            mark = visit_mark(rows[worker], wall)
            old = previous.get(worker)
            observed[worker] = old if old and old[0] == mark else [mark, now]
        data["silence"] = dict(owner=identity, check=now, wall=wall, observed=observed)
        notify.save(path, data)
        return {worker for worker, (_, first) in observed.items() if now - first >= 240}


def look(home, *, places=None, local=True):
    from .compute_maintenance import alive
    from .slot_holders import _profiles

    faults, unread, remarks = [], [], []
    now, machines, oldest = time.time(), 0, None

    def error(profile, name, reason):
        unread.append(dict(profile=profile, name=name, reason=str(reason)))

    if places is None:
        known = _profiles()
        if known is None:
            error(None, "profiles", "Could not read profile configuration.")
        places = compute_top.homes(home, known=known or {})
    for place, profile in places.items():
        errors = {}
        needed = 0
        try:
            from .compute_notify import failure, journal

            if problem := failure(place):
                faults.append(issue(place, profile, None, "notification_failed", detail=problem))
        except READ_ERRORS as exc:
            error(profile, "notification program", type(exc).__name__)
        with suppress(*READ_ERRORS):  # The timer observations below name a journal that cannot be read.
            if since := journal(place).get("running"):
                text = f"The on_fault program has been running since {utc(since)}. Later changes wait for its end."
                remarks.append(dict(profile=profile, lease=None, code="notification_running", text=text))
        try:
            rows = records(place, errors)
            for name, reason in errors.items():
                error(profile, name, reason)
            rows = {k: v for k, v in rows.items() if (v.get("compute") or {}).get("class") == "dot_draft"}
            active = any(not other_build(row) for row in rows.values())
            running = active and alive(place)
            if active and not running:
                faults.append(issue(place, profile, None, "timer_missing"))
            registration = None
            if active:
                try:
                    registration = compute_autostart.state(place, strict=True)
                    if registration != compute_autostart.ON:
                        faults.append(
                            issue(
                                place,
                                profile,
                                None,
                                "autostart_off",
                                detail=f"Automatic restart registration is {registration}.",
                            )
                        )
                except READ_ERRORS as exc:
                    error(profile, "autostart", type(exc).__name__)
            from .compute_disturbance import contract_findings
            from .compute_maintenance import silent

            for finding in contract_findings(rows).values():  # Once for an account, not for each of its leases.
                faults.append(issue(place, profile, None, "contract_changed", detail=finding["detail"]))

            ours = {key: row for key, row in rows.items() if not other_build(row)}
            try:
                problem = silent(place, ours) if running else None
                stale = confirmed_silence(place, problem, ours)
            except READ_ERRORS as exc:
                error(profile, "timer observations", type(exc).__name__)
                stale = set()
            for handle, row in rows.items():
                machines += 1
                try:
                    faults.extend(
                        lease_faults(
                            place,
                            profile,
                            handle,
                            row,
                            now,
                            running,
                            remarks,
                            stale=handle in stale,
                            registration=registration,
                        )
                    )
                    needed = max(needed, row["compute"].get("grant") or 0)
                    from .compute_maintenance import last_visit

                    if at := last_visit(row):
                        oldest = min(at, oldest or at)
                except READ_ERRORS as exc:
                    error(profile, handle, getattr(exc, "code", str(exc)))
            if names := [r["text"] for r in remarks if r["profile"] == profile and r["code"] == "traffic_readable"]:
                remarks[:] = [r for r in remarks if r["profile"] != profile or r["code"] != "traffic_readable"]
                text = (
                    f"The proxy of the platform can read the HTTPS of {', '.join(names)}. That is the usual way of a "
                    "guest. To use another one, start it with --via warp."
                )
                remarks.append(dict(profile=profile, lease=None, code="traffic_readable", text=text))
        except READ_ERRORS as exc:
            error(profile, "leases", getattr(exc, "code", str(exc)))
        try:
            if fault := signin(place, profile, now, needed):
                faults.append(fault)
        except READ_ERRORS as exc:
            error(profile, "sign-in", getattr(exc, "code", type(exc).__name__))
    if local:
        try:
            if pending := publication():
                faults.append(pending)
            remarks.append(local_memory())
        except READ_ERRORS as exc:
            error(None, "installation", type(exc).__name__)
    counts = dict(machines=machines, profiles=len(places), faults=len(faults), unread=len(unread))
    return dict(
        schema="compute-health/1",
        at=utc(now),
        ok=not faults and not unread,
        faults=faults,
        remarks=remarks,
        unread=unread,
        counts=counts,
        oldest_visit=utc(oldest) if oldest else None,
    )


def show(home, as_json):
    report = look(home)
    if as_json:
        print(json.dumps(report, ensure_ascii=False))
    elif report["ok"]:
        from .compute_lifecycle import timestamp

        c = report["counts"]
        age = (
            " Seen " + compute_machine.span(time.time() - timestamp(report["oldest_visit"])) + " ago."
            if report["oldest_visit"]
            else ""
        )
        print(f"{c['machines']} machines on {c['profiles']} accounts are all right.{age}")
    else:
        for fault in report["faults"]:
            where = " / ".join(filter(None, (fault["profile"], fault["lease"]))) or "Installation"
            print(f"{where} ({fault['code']}, since {fault['since'] or 'unknown'}): {fault['text']}")
            if fault["repair_argv"]:
                from .compute_copy import command_text

                print("  " + command_text(fault["repair_argv"]))
        for record in report["unread"]:
            print(f"Could not read {record['profile'] or 'local'} {record['name']}: {record['reason']}")
    return 2 if report["unread"] else int(bool(report["faults"]))
