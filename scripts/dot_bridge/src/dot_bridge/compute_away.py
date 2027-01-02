# SPDX-License-Identifier: 0BSD
"""Check the leases on this PC before switching it off."""

from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import ExitStack, suppress
import json
from time import sleep as wait
from datetime import UTC, datetime
import os
import time

from . import compute_lifecycle as life, compute_maintenance, compute_unsaved
from .asb import AsbClient
from .auth import AuthManager
from .backend import DotsBackendClient
from .compute_draft import other_build
from .compute_session import alias_of
from .env_access import Environments
from .upstream import request_deadline


def manager_for(stack, home, args):
    auth = AuthManager(home, allow_direct_refresh=args.allow_direct_refresh)
    backend = stack.enter_context(DotsBackendClient(auth, base_url=args.base_url))
    asb = stack.enter_context(AsbClient(auth, asb_url=args.asb_url))
    return Environments(home, backend, asb)


def fresh(manager):
    return Environments(manager.home, manager.backend, manager.asb)


def profiles(context):
    homes = {p.codex_home: p.name for p in context.discovered}
    homes.setdefault(context.codex_home, context.name)
    return homes


def fleet(context, args, visit, *, manager=None, visible=None, budget=10):
    homes = profiles(context) if manager is None else {manager.home: context.name}
    results = []

    def one(item):
        m, handle, row, name = item
        try:
            with request_deadline(time.monotonic() + budget):
                entry = visit(fresh(m), handle, row)
        except Exception as exc:
            entry = dict(exit_code=1, reason=getattr(exc, "code", type(exc).__name__))
        return dict(entry, handle=handle, name=name)

    with ExitStack() as stack:
        work = []
        for home, profile in homes.items():
            try:
                errors = {}
                local = manager or Environments(home, None, None)
                rows = local.records(errors=errors)
                for key, reason in errors.items():
                    handle = key.removeprefix("lease ")
                    if visible is None or handle in visible:
                        results.append(dict(name=f"{profile}/{key}", reason=reason, exit_code=1))
                m = manager
                for handle, row in rows.items():
                    if visible is not None and handle not in visible:
                        continue
                    member = row.get("compute")
                    if not member or row.get("state") != "running" or member.get("class") != "dot_draft":
                        continue
                    if other_build(row):
                        name = f"{profile}/{handle}" if len(homes) > 1 else handle
                        results.append(dict(handle=handle, name=name, reason="unsupported_lease_record", exit_code=1))
                        continue
                    name = alias_of(member) or handle
                    if len(homes) > 1:
                        name = f"{profile}/{name}"
                    m = m or manager_for(stack, home, args)
                    work.append((m, handle, row, name))
            except Exception as exc:
                results.append(dict(name=profile, reason=getattr(exc, "code", type(exc).__name__), exit_code=1))
        with ThreadPoolExecutor(max_workers=10) as pool:
            results.extend(pool.map(one, work))
    return results


def renew(manager, handle, row):
    member = row["compute"]
    if (
        manager._stop_request(handle).exists()
        or row.get("release_pending")
        or member.get("replacement_old")
        or member.get("replacement_retire")
        or life.another_machine(member)
    ):
        return dict(exit_code=1, reason="ending_or_replaced")
    out, code = life.compute_extend(manager, handle)
    entry = {k: out[k] for k in ("reason", "service_expires_at", "previous_expires_at") if out.get(k)}
    entry["exit_code"] = code
    if out.get("reason") in ("machine_deleted", "lease_expired"):
        return entry
    if life.quiet_notice(row):
        entry["unsaved_unknown"] = "lease_quiet"
    else:
        try:
            if code:
                life.local(manager, handle, row)
            # Expiry does not make the final output copy that down makes.
            found = compute_unsaved.look(manager, row, [], limit=3)
            found.pop("verified_copies", None)
            entry["unsaved"] = found
        except Exception as exc:
            entry["unsaved_unknown"] = getattr(exc, "cause", None) or getattr(exc, "code", type(exc).__name__)
    return entry


def pending_update():
    from .release_layout import VERSIONS, install_root
    from .fileio import read_shared

    notice = compute_maintenance.waiting_launcher()
    if notice:
        return notice
    try:
        root = install_root()
        if (
            os.name == "posix"
            and root.parent.name == "tools"
            and (root.parents[1] / "installer-pending.json").is_file()
        ):
            return "Installation is pending. Run the installer again to finish it."
        intent = json.loads(read_shared(root / VERSIONS / "first-publication.json"))
        if intent.get("status") == "pending":
            return "An update is pending. Run dot_bridge doctor to check publication."
    except FileNotFoundError:
        pass
    except (OSError, ValueError, AttributeError):
        return "Update status unknown. Run dot_bridge doctor."
    return None


def simulate(context, args, duration, manager, visible, cancel=None):
    from .compute_admission import seconds
    from .compute_back import back
    from .compute_draft import service_time
    from .errors import ValidationError
    from .fileio import atomic_write_text, read_shared

    from .codex_limits import _boot
    from .podssh_pool import identity

    length = seconds(duration)
    pid, birth = identity(os.getpid())
    boot = _boot()
    homes = profiles(context) if manager is None else {manager.home: context.name}
    marks = {}

    def restore(local, path, contents):
        # Another test may have started after ours expired.
        with suppress(OSError, TimeoutError), local.lock:
            if read_shared(path) == contents:
                path.unlink()

    with ExitStack() as stack:
        for home in homes:
            if cancel is not None and cancel.is_set():
                raise CancelledError
            local = manager or Environments(home, None, None)
            machines = {}
            marks[home] = dict(at=service_time(), local=time.time(), machines=machines)
            for handle, row in local.records().items():
                if visible is not None and handle not in visible:
                    continue
                if row.get("state") == "running" and (member := row.get("compute")) and not other_build(row):
                    machines[handle] = dict(name=alias_of(member) or handle, grant=member.get("grant"))
            if not machines:
                continue
            path = compute_maintenance.pause_path(home)
            with local.lock:
                if compute_maintenance.pause_mark(home):
                    raise ValidationError("An away test is running. Wait for it to finish before starting another.")
                now = time.time()
                contents = json.dumps(
                    dict(
                        pid=pid,
                        birth=birth,
                        boot=boot,
                        start=now,
                        end=now + length,
                        tick=time.monotonic(),
                        handles=sorted(machines),  # Only these. A machine made meanwhile is renewed as always.
                    )
                )
                atomic_write_text(path, contents, private=True)
                stack.callback(restore, local, path, contents)
        if any(m["machines"] for m in marks.values()):
            if cancel is None:
                wait(length)
            elif cancel.wait(length):
                raise CancelledError
    return back(context, args, manager=manager, visible=visible, marks=marks)


def away(context, args, until=None, *, manager=None, visible=None, http=False, test=None, cancel=None):
    if test is not None:
        from .errors import ValidationError

        if until is not None:
            raise ValidationError("Use either --until or --test. No renewal was paused.")
        return simulate(context, args, test, manager, visible, cancel)

    target = life.parse_until(until) if until is not None else None

    def visit(m, handle, row):
        entry = renew(m, handle, row)
        if manager is None:
            entry["_home"] = m.home
        return entry

    rows = fleet(context, args, visit, manager=manager, visible=visible, budget=compute_maintenance.TRY_S)
    now = life.recent_service_time(life.CLOCK_SKEW_TTL_SECONDS)
    if now is None:
        now = time.time()
    ends = []
    short = []
    unknown = []
    for entry in rows:
        home = entry.pop("_home", None)
        name = entry["name"]
        end = entry.get("service_expires_at")
        if end:
            stamp = life.timestamp(end)
            ends.append(stamp)
            # Extend requires movement. Away asks whether the verified end covers the absence.
            if target is not None and entry.get("reason") == "lease_not_extended":
                entry["exit_code"] = 0
            if stamp <= now:
                entry.update(exit_code=1, grant_expired=True)
            if target is not None and stamp < target:
                short.append(name)
                entry["exit_code"] = 1
                entry["ends_before"] = True
        else:
            unknown.append(name)
            entry["exit_code"] = 1
        if found := entry.pop("unsaved", None):
            entry["work"] = compute_unsaved.summary(found, False).replace(" outside the outputs", " on disk")
            if not http:
                entry["unsaved"] = found
        if entry.get("work") or entry.get("ends_before") or entry.get("unsaved_unknown"):
            if home is None:
                step = f"Call compute_checkpoint with lease {entry['handle']}"
            else:
                from .msys_paths import bridge_command

                command = bridge_command(
                    ["dot_bridge", "--codex-home", str(home), "compute", "checkpoint", entry["handle"]]
                )
                step = f"Run {command}"
            entry["next_step"] = f"{step} and copy other work before switching off."
        elif entry["exit_code"]:
            entry["next_step"] = "Check the lease with dot_bridge compute list."
    summary = "No running machines."
    if rows:
        summary = "No deadlines confirmed."
    if ends:
        earliest = datetime.fromtimestamp(min(ends), UTC).astimezone().isoformat(timespec="seconds")
        summary = f"Earliest verified grant ends at {earliest} ({len(ends)} verified)."
    summary += "".join(f" {name} ends before." for name in short)
    summary += "".join(f" {name} unconfirmed." for name in unknown)
    for row in rows:
        if row.get("grant_expired"):
            summary += f" {row['name']}: verified grant expired."
        elif row["exit_code"] and row.get("service_expires_at") and not row.get("ends_before"):
            summary += f" {row['name']}: {row.get('reason') or 'renewal failed'}."
    code = int(any(row["exit_code"] for row in rows))
    return dict(
        machines=rows, until=until, pending_update=None if http else pending_update(), summary=summary, exit_code=code
    )


def away_text(report):
    lines = []
    if update := report["pending_update"]:
        lines.append(update)
    for r in report["machines"]:
        parts = [r["name"], r.get("service_expires_at"), r.get("reason"), r.get("work")]
        if why := r.get("unsaved_unknown"):
            parts.append(f"Unsaved work unknown ({why}).")
        lines.append(" ".join(filter(None, [*parts, r.get("next_step")])))
    return "\n".join([*lines, report["summary"]])
