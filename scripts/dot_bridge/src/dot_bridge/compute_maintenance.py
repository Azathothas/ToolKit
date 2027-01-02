"""One local maintenance process for the profile's compute leases, exiting with the last lease or with its home.

The timer renews each due grant independently, including while the lease is being repaired. The renewals of many leases
go one after the other, the most urgent first. Up to four visits
check, repair, copy or retire leases under their work locks. A
visit that finds the lock taken waits some seconds and then writes down who held it.

An update replaces the program while the timer runs. The timer notices that, ends its visits between two steps and
starts the new program. If that one does not come, the old one goes on.
"""

import math
import os
import re
import subprocess
import sys
import threading
import time
from contextlib import contextmanager, suppress
from pathlib import Path

from filelock import Timeout

from .windows_console import NO_WINDOW
from . import __version__, compute_notify, compute_record
from .auth import AuthManager
from .compute_record import HandedOver, clock_text, describe, holder, leaving, noted
from .diagnostic_state import auth_stamp, revoked_sign_in
from .env_access import RECHECK_S, Environments
from .errors import BridgeError
from .upstream import current_deadline, extend_deadline, own_deadline, request_deadline

MAX_VISITS = 4
PASS_S = 5  # Pause between two looks at the due leases.
LOCK_WAIT_S = 20
RENEW_BUDGET_S = 90
TRY_S = 45
VISIT_BUDGET_S = 300
# A restarted guest boots and is certified again, and outputs can be large: minutes, not seconds.
REPAIR_BUDGET_S = 2700
VISIT_WORK_S = 2 * REPAIR_BUDGET_S  # One visit can repair the machine and copy its outputs.
BACKOFF_S = 300
LOST_S = 90  # A machine that is away is looked at again within 1 to 2 minutes, however long it stays away.
# The renewals of many leases go one after the other, the most urgent first. Another tool did 71 in half an hour, at
# most 22 in two minutes, without a refusal. {less time left than this: (how many a pass begins, how many run)}.
LAST_S = 120  # In these the lease with the least time goes first, whoever had a try already.
RENEWAL_PACE = {LAST_S: (20, 200), 600: (10, 100), 3600: (2, 12)}
CALM_GAP_S = 10  # With more time left: one after this pause, so 100 leases of one minute take 17 minutes.
UNREADABLE_S = 600
GONE_LOOKS = 2  # So many looks in a row have to miss the files of the home.
EMPTY_LOOKS = 2  # So many looks in a row have to find no lease before the timer ends.
# How long the visits may take to end after an update. A guest that boots right now cannot be interrupted.
HAND_OVER_S = 120
SUCCESSOR_S = 60
FOREIGN_S = 2  # A publication can make the own timer look foreign for a moment.
STARTS = 3  # So many timers are started one after the other, while nobody holds the lock.
HAND_OVER_AGAIN_S = 300
_in_timer = False


MARK_S = 60  # The mark of the last pass goes to the disk at most so often while nothing changes.


def pause_path(home):
    return home / ".dot_bridge/env/away-test.json"


def pause_mark(home):
    """A dead client, a changed PC clock or a broken mark must never disable renewal indefinitely."""
    import json
    from .fileio import read_shared

    if home is None:
        return None
    try:
        path = pause_path(home)
        if not path.is_file():
            return None
        from .codex_limits import _boot
        from .podssh_pool import alive as owner_alive

        mark = json.loads(read_shared(path))
        start, tick, end = mark["start"], mark["tick"], mark["end"]
        if (
            math.isfinite(start)
            and math.isfinite(end)
            and start <= time.time() < end
            and 0 <= time.monotonic() - tick < end - start
            and isinstance(mark["handles"], list)
            and type(mark["pid"]) is int
            and 0 < mark["pid"] < 2**32
            and type(mark["birth"]) in (int, float)
            and mark["boot"] == _boot()
            and owner_alive((mark["pid"], mark["birth"]))
        ):
            return mark
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        pass
    return None


def paused(home, worker):
    mark = pause_mark(home)
    return mark is not None and worker in mark["handles"]


def timer_lock(home):
    return compute_record.LeaseFileLock(
        str(home.resolve() / ".dot_bridge/env/compute-timer.lock"), timeout=0, mode=0o600
    )


def alive(home):
    """The timer process of this profile runs. It holds its lock for as long as it lives."""
    if not (home / ".dot_bridge/env").is_dir():
        return False
    try:
        with timer_lock(home):
            return False
    except Timeout:
        return True


def looked_after(manager, row):
    """A live timer visits this lease, so the unasked check of a server adds nothing but a taken lock and a changed
    record. The visit of the timer is the same one (_check_lease) and can do more. A timer that hangs, or one of an
    older build that cannot look, does not tick. A lease that retires is everybody's work, as before."""
    from .compute_admission import timer_check, timer_leases
    from .compute_draft import other_build

    member = row.get("compute")
    if row.get("state") != "running" or not isinstance(member, dict) or "admission" not in member or other_build(row):
        return False
    try:
        # Whether the tick came after the last checks matters for an admission (R8), not here.
        seen = {**member, "checks_completed_at": 0}
        return alive(manager.home) and timer_check(seen, row, leases=timer_leases(manager))["ok"]
    except (BridgeError, OSError, KeyError, TypeError, ValueError, Timeout):
        return False


def living(home, check=None):
    """Cache liveness and, when needed, the timer owner for one profile report."""
    from functools import cache

    return cache(lambda *, owner=False: holder(timer_lock(home).lock_file) if owner else (check or alive)(home))


HELD = "Another program holds the lease timer of this profile and does not visit this machine"
FIND_TIMER = {
    "win32": "Get-CimInstance Win32_Process | Where CommandLine -Match 'dot_bridge[.]compute_maintenance' | "
    "Format-List ProcessId, CommandLine",
    "darwin": "pgrep -fl dot_bridge.compute_maintenance",
}


def waiting_launcher():
    """What to close so that the update can replace the launcher, or None if no update waits. The same for all leases."""
    if os.name != "nt" or _in_timer:
        return None
    import json
    import psutil
    from .fileio import read_shared
    from .release_layout import install_root
    from .upgrade_install import NAMES, owner_counts, replacement_stage

    try:
        stage = replacement_stage(install_root())
        if not (stage / "publishing").is_file() or not json.loads(read_shared(stage / "plan.json")).get("finish"):
            return None
        blocked = json.loads(read_shared(stage / "pending.json"))["blocked"]
        bins = Path(json.loads(read_shared(stage / "owner.json"))[1])
        # Saved PIDs can have been reused. Verify their image before naming any parent application.
        pids = set()
        for name in NAMES.intersection(blocked):
            for pid in blocked[name]:
                with suppress(psutil.Error, OSError):
                    if Path(psutil.Process(pid).exe()) == bins / name:
                        pids.add(pid)
        counts = owner_counts(pids)
    except (OSError, ValueError, LookupError, TypeError, psutil.Error):
        return None
    programs = ", ".join(f"{name} ({count})" for name, count in counts.items())
    return (
        f"Close {programs} to finish the update."
        if programs
        else "Close programs using the launcher to finish the update."
    )


def publication_notice(row, check=None, *, waiting=waiting_launcher):
    """A held Windows launcher delays publication independently of lease maintenance."""
    if not (action := waiting()):
        return None
    from .compute_admission import timer_check, was_admitted

    if (check or timer_check(row["compute"], row))["ok"]:
        effect = (
            "Lease renewal continues while the update waits."
            if was_admitted(row)
            else "The timer is visiting. Renewal starts after admission."
        )
    else:
        effect = "The timer visit is unconfirmed. Do not rely on renewal beyond the current grant."
    return f"The update is waiting to replace the launcher. {effect} {action}"


def last_visit(row):
    member = row["compute"]
    timer = member.get("timer") or {}
    marks = (timer.get("last_tick"), timer.get("noted_at"), member.get("checks_completed_at"), row.get("create_at"))
    return max((m for m in marks if isinstance(m, (int, float))), default=0)


def held(home, row, name):
    """Why nobody looks after this machine although a timer runs, and what helps. Or None.

    The timer notes beside its lock which records it reads. One that reads ours has its own words for what keeps it
    from a visit, and nobody may be told to end it. A timer of an early test build leaves no note."""
    from .compute_admission import R8_WAIT_S
    from .compute_draft import SCHEMA

    last = last_visit(row)
    if row.get("state") != "running" or not last or time.time() - last < R8_WAIT_S or not alive(home):
        return None
    note = holder(timer_lock(home).lock_file)
    if note and note.get("schema") == SCHEMA:
        return None
    find = FIND_TIMER.get(sys.platform, "pgrep -af dot_bridge.compute_maintenance")
    who = (
        f"It is process {note['pid']}, since {clock_text(note['since'])}."
        if note
        else f"Its process number is unknown. This command shows it: {find}. Take the one whose command line ends with "
        "the folder of this profile."
    )
    return (
        f"{HELD}, probably the timer of an older or another installation. Nothing renews the machine or copies its "
        f"outputs. {who} End that process, then run dot_bridge compute up --resume {name}."
    )


def lock_holder(home):
    """Who holds compute-timer.lock, for a lease that the timer has not visited."""
    if not alive(home):
        return (
            "No process holds compute-timer.lock, so no lease timer runs. dot_bridge compute up --resume NAME starts it"
        )
    note = holder(timer_lock(home).lock_file)
    if not note:
        find = FIND_TIMER.get(sys.platform, "pgrep -af dot_bridge.compute_maintenance")
        return f"A process without a note holds compute-timer.lock. This command shows it: {find}"
    return f"Process {note['pid']} holds compute-timer.lock since {clock_text(note['since'])} and has not visited this lease yet"


def visit_mark(row, now):
    """When the timer last worked on this lease itself. A renewal or an overdue note is no such proof: both can arrive
    while the visit is stuck. A failed check or a busy work lock is one."""
    timer = row["compute"].get("timer")
    if not isinstance(timer, dict):
        return None
    marks = [timer.get("last_tick")]
    for key, field, value in (("failed", "step", "check"), ("skipped", "reason", "lease_busy")):
        note = timer.get(key)
        if isinstance(note, dict) and note.get(field) == value:
            marks.append(note.get("at"))
    return max((m for m in marks if isinstance(m, (int, float)) and m <= now), default=None)


def silent(home, rows, *, progress=None):
    """Return the live timer and generations for which it has no recent evidence of a visit."""
    from .compute_draft import service_time
    from .compute_machine import STALE_S

    now = time.time()
    missing = []
    for worker, row in rows.items():
        member = row["compute"]
        if row.get("state") != "running":
            continue
        timer = member.get("timer") or {}
        tick = timer.get("last_tick") if isinstance(timer, dict) else None
        if isinstance(tick, (int, float)) and 0 <= now - tick <= STALE_S:
            continue
        if (quiet := compute_record.quiet_deadline(member)) and quiet > service_time(now):
            continue
        marks = (row.get("create_at"), row.get("created"), member.get("checks_completed_at"), visit_mark(row, now))
        if not any(isinstance(t, (int, float)) and 0 <= now - t <= STALE_S for t in marks):
            missing.append(worker)
    if not missing:
        return None
    owner = holder(timer_lock(home).lock_file)
    if not owner or owner.get("action") != "lease timer" or now - owner["since"] <= STALE_S:
        return None
    for worker in rows:
        work = holder(home / ".dot_bridge/env" / (worker + ".lock"))
        if (
            work
            and work["pid"] == owner["pid"]
            and (work.get("repairing") or work.get("step") in ("copying the declared outputs", "starting the guest"))
        ):
            if now - work["since"] <= REPAIR_BUDGET_S:
                return None
            if progress is not None:
                copy = rows[worker]["compute"].get("copy_progress") or {}
                progress[worker] = [work["since"], work.get("step"), copy.get("archive"), len(copy.get("hashes", ()))]
    return owner, missing


def timer_python(owner, home):
    """A matching schema or version alone says nothing about the installation."""
    import psutil

    try:
        words = psutil.Process(owner["pid"]).cmdline()
        if (
            words[1:-1] in (["-I", "-m", "dot_bridge.compute_maintenance"], ["-m", "dot_bridge.compute_maintenance"])
            and Path(words[-1]) == home.resolve()
            and Path(words[0]).is_absolute()
        ):
            return Path(words[0])
    except (psutil.Error, OSError, ValueError):
        pass
    return None


def our_timer(owner, home):
    return timer_python(owner, home) == Path(sys.executable)


def restart_path(home):
    return home / ".dot_bridge/env/compute-timer.restart"


# Allow a full visit budget, including a pass (5 s comparison), handover (120 + 60 s)
# and the pause before another look. A blocked local read has no such deadline.
RESTART_GRACE_S = VISIT_BUDGET_S


def ensure(home, rows=None):
    """Ask a silent timer to hand over first. A later check can recover a blocked main loop."""
    if spawn(home) is not None:
        return "started"
    if _in_timer:
        return "running"
    try:
        if rows is None:
            rows = Visits(lambda: Environments(home, None, None)).leases()
        progress = {}
        if (problem := silent(home, rows, progress=progress)) and our_timer(problem[0], home):
            path = restart_path(home)
            with compute_record.LeaseFileLock(str(path) + ".lock", timeout=0, mode=0o600):
                return request_restart(home, path, *problem, progress)
    except (BridgeError, OSError, ValueError, TypeError, AttributeError, KeyError, Timeout):
        if not alive(home):
            return "started" if spawn(home) is not None else "running"
    return "running"


def request_restart(home, path, owner, missing, progress):
    import json
    from .fileio import atomic_write_text, read_shared

    prior = {}
    with suppress(FileNotFoundError, ValueError):
        saved = json.loads(read_shared(path))
        if isinstance(saved, dict):
            prior = saved
    now = time.time()
    recent = {key: when for key, when in prior.get("recent", {}).items() if 0 <= now - when < REPAIR_BUDGET_S}
    missing = [key for key in missing if key not in recent]
    if not missing:
        return "running"
    same = prior.get("pid") == owner["pid"] and prior.get("since") == owner["since"]
    causes = set(missing).intersection(prior.get("workers", ()))
    if same and causes and progress == prior.get("progress", {}):
        if now - path.stat().st_mtime < RESTART_GRACE_S:
            return "restart_requested"
        from .compute_autostart import leases, log, stop_timer

        # The first snapshot may predate a visit, a new repair or a renewal.
        rows = leases(home)
        current = {}
        problem = silent(home, rows, progress=current)
        if not problem or problem[0] != owner or causes.isdisjoint(problem[1]) or current != progress:
            return "running"
        for row in rows.values():
            renewal = row["compute"].get("renewal") or {}
            if now - renewal.get("attempt_at", 0) <= RENEW_BUDGET_S + LOCK_WAIT_S:
                return "restart_requested"
        if stop_timer(home, False, expected=owner)["timer"] != "stopped":
            return "running"
        with suppress(OSError, ValueError, KeyError, TypeError):
            record_restart(home, owner["pid"])
        started = spawn(home) is not None
        log(
            home,
            f"Stopped unresponsive lease timer {owner['pid']} after five minutes without handover. "
            + ("Started a replacement." if started else "Another timer holds the lock."),
        )
        return "restarted" if started else "running"
    request = dict(pid=owner["pid"], since=owner["since"], workers=missing, progress=progress, recent=recent)
    atomic_write_text(path, json.dumps(request), private=True)
    return "restart_requested"


def record_restart(home, pid):
    """Give each affected generation a repair window from replacement, even after a long wait."""
    import json
    from .fileio import atomic_write_text, read_shared

    path = restart_path(home)
    request = json.loads(read_shared(path))
    if request["pid"] == pid:
        request.setdefault("recent", {}).update(dict.fromkeys(request["workers"], time.time()))
        atomic_write_text(path, json.dumps(request), private=True)


def restart_due(home, visits):
    """Only the addressed process acts. Recheck the lease and protect work started after the request."""
    import json
    from .fileio import atomic_write_text, read_shared

    path = restart_path(home)
    if not path.is_file():
        return False
    try:
        request = json.loads(read_shared(path))
        if request["pid"] != os.getpid() or not request["workers"]:
            return False
        now = time.monotonic()
        if any(
            r.is_alive() and time.time() - r.begun <= RENEW_BUDGET_S + LOCK_WAIT_S for r in visits.renewals.values()
        ):
            return False
        rows = visits.leases()
        for key, thread in visits.threads.items():
            if not thread.is_alive():
                continue
            progress = visits.progress[key]
            if now - visits.started[key] < VISIT_BUDGET_S or now < progress.get("protected", 0):
                return False
            if "protected" in progress:
                # A repair can span several steps. Copies commit one hash per verified part.
                # Even beyond the work deadline, never interrupt a step that is still advancing.
                copy = rows.get(key, {}).get("compute", {}).get("copy_progress") or {}
                mark = progress["step"], copy.get("archive"), len(copy.get("hashes", ()))
                if progress.get("last_progress") != mark:
                    progress.update(last_progress=mark, protected=now + VISIT_BUDGET_S)
                    return False
        problem = silent(home, rows)
        if problem and set(problem[1]).intersection(request["workers"]):
            return problem[0]["since"] == request["since"]
        # The timer caught up. A later stall needs its own grace period, and a healthy
        # timer should not read the whole journal twice on every pass.
        with compute_record.LeaseFileLock(str(path) + ".lock", timeout=0, mode=0o600):
            if json.loads(read_shared(path)) == request:
                if request.get("recent"):
                    atomic_write_text(path, json.dumps(dict(request, workers=[])), private=True)
                else:
                    path.unlink()
        return False
    except (BridgeError, OSError, ValueError, KeyError, TypeError, Timeout):
        return False


def timer_place(owner, home):
    """Where another copy of the timer runs from: "elsewhere" in another installation, "selected" in the release that
    this one has chosen by now. None for anything else."""
    from .release_layout import VERSIONS, install_root, selected

    with suppress(OSError, ValueError):
        if python := timer_python(owner, home):
            prefix = python.parent.parent
            if (prefix / "pyvenv.cfg").is_file():
                root = install_root()
                if install_root(prefix) != root:
                    return "elsewhere"
                if prefix != Path(sys.prefix):
                    tag = selected(root / VERSIONS)
                    if prefix == (root / VERSIONS / tag / "tools/dot-bridge" if tag else root):
                        return "selected"
    return None


def held_original(owner, home):
    """The 0.2.4 timer understands these leases. A held original image can leave its fingerprint unchanged."""
    if os.name != "nt" or owner.get("version") != "0.2.4":
        return False
    import filecmp
    from .release_layout import install_root, public_launcher
    from .upgrade_install import publishing_build

    with suppress(OSError, ValueError, LookupError, TypeError):
        if python := timer_python(owner, home):
            prefix = python.parent.parent
            if publishing_build(prefix) == install_root():
                public = public_launcher(prefix)
                return filecmp.cmp(public, python.with_name(public.name), shallow=False)
    return False


def may_look_after(owner, home, *, guest=True):
    """This timer can take a machine of this program, whoever started it and from whichever copy of the release."""
    from .compute_draft import SCHEMA
    from .distribution import running_build

    if owner.get("schema") != SCHEMA:
        return False
    if owner.get("version") == __version__:
        return owner.get("build") == running_build() or timer_place(owner, home) is not None
    return not guest and held_original(owner, home)  # It does not know the kit of a guest and refuses the machine.


def before_our_kit(owner):
    """This timer is of a release that does not know the kit of our guests, so it refuses each of them. Any other one
    looks after them, also that of a newer release or of another installation."""
    from .compute_guest import KIT_SINCE
    from .distribution import running_build

    if owner.get("build") == running_build():
        return False  # A development build can carry the next kit before the release number changes.

    version = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", str(owner.get("version")))
    return bool(version) and tuple(map(int, version.groups())) < KIT_SINCE


def in_the_way(home, name):
    """(why no visit of the timer that runs can end the start of a guest, the command that stops it), or None."""
    from .compute_session import command_text
    from .install_mcp import launcher_command

    owner = holder(timer_lock(home).lock_file)
    if not owner or owner.get("action") != "lease timer" or may_look_after(owner, home) or not before_our_kit(owner):
        return None
    argv = [launcher_command(), "--codex-home", str(home.resolve()), "compute", "autostart", "stop"]
    return (
        f"The lease timer of this profile (process {owner['pid']}) runs dot_bridge {owner.get('version') or 'unknown'}. "
        f"It refuses a guest of {__version__}, so this start cannot end beside it. Stop it with {command_text(argv)}, "
        f"then run dot_bridge compute up --resume {name}.",
        argv,
    )


def before_purchase(home, say, *, guest=True, resumed=None):
    """Return when a timer runs that can look after a new machine, or when none ever ran or the last one ended in
    order: the purchase starts it then.

    An update publishes, hands over, ends and starts timers while this looks. One look can fall between two of these
    steps, so only a timer that fits ends the wait, or a state that lasts, or a start that the system refuses."""
    from .compute_session import command_text
    from .install_mcp import launcher_command

    lock = timer_lock(home)
    if not Path(lock.lock_file).parent.is_dir():
        return
    try:
        with lock:
            if not compute_record.note_path(lock.lock_file).exists():
                return
    except Timeout:
        pass  # The timer still holds its lock. An unlocked note can also be a handover in progress.
    until = time.monotonic() + HAND_OVER_S + 2 * PASS_S + SUCCESSOR_S
    if (deadline := current_deadline()) is not None:
        until = min(until, deadline)
    child = seen = None
    starts, lasts_since, fault, announced = 0, 0.0, "", False
    while True:
        owner = holder(lock.lock_file)
        if owner and owner.get("action") != "lease timer":
            owner = None
        if owner and (may_look_after(owner, home, guest=guest) or resumed and not before_our_kit(owner)):
            return
        foreign = bool(owner) and timer_place(owner, home) == "elsewhere"
        held = bool(owner) or alive(home)
        starting = child is not None and child.poll() is None
        now = time.monotonic()
        if seen != (state := (owner and owner["pid"], foreign, held, starting, starts)):
            seen, lasts_since = state, now
        lasted = now - lasts_since
        if now >= until or (foreign and lasted >= FOREIGN_S) or (held and not owner and lasted > 2 * PASS_S):
            break
        if not held and (not starts or (not starting and lasted >= PASS_S)):
            if starts == STARTS:
                break
            try:
                child = spawn(home)
            except OSError as exc:
                fault = f" ({exc})"
                break
            starts += 1
        if not announced:
            what = f"checking {resumed}" if resumed else "allocating a machine"
            say(f"Waiting for lease timer handover before {what}.")
            announced = True
        time.sleep(0.2)

    command = [launcher_command(), "--codex-home", str(home.resolve()), "compute", "autostart"]
    nothing = f"The checks of {resumed} did not begin." if resumed else "No machine was requested."
    if owner:
        next_argv = [*command, "stop"]
        detail = (
            f"Lease timer process {owner['pid']} has not handed this profile to {__version__}. {nothing} "
            f"After its active work finishes, stop that timer with {command_text(next_argv)}, then repeat the command."
        )
    elif alive(home):
        next_argv = None
        find = FIND_TIMER.get(sys.platform, "pgrep -af dot_bridge.compute_maintenance")
        detail = f"The timer lock for {home} has no verified owner. {nothing} Identify the process with {find}."
    else:
        next_argv = [*command, "check"]
        detail = f"The replacement lease timer did not start{fault}. {nothing} Run {command_text(next_argv)}."
    raise BridgeError(detail, code="lease_busy", details={"reason": "lease_timer_incompatible", "next_argv": next_argv})


def ensure_for_leases(manager, *, records=None):
    """Before a command that relies on it: start a missing timer, if this profile has a lease to look after."""
    from .compute_revive import entries

    try:
        if (rows := Visits(lambda: manager).leases(records)) or entries(manager.home):
            return ensure(manager.home, rows)
    except Exception:  # noqa: BLE001
        pass  # The command itself reports what is wrong with the lease.
    return None


def time_for_repair():
    """A certification takes minutes. A short check of another process, such as the gateway's, never starts one."""
    return _in_timer or current_deadline() is None


@contextmanager
def bounded_dns():
    """Only in the standalone timer. Socket timeouts start after the system resolver returns."""
    import socket
    from concurrent.futures import Future

    resolve = socket.getaddrinfo
    slots = threading.BoundedSemaphore(MAX_VISITS + max(limit for _, limit in RENEWAL_PACE.values()))

    def lookup(*args, **kwargs):
        reply = Future()

        def run():
            try:
                reply.set_result(resolve(*args, **kwargs))
            except BaseException as exc:
                reply.set_exception(exc)
            finally:
                slots.release()

        # A single lookup must fit inside a 20 s lease RPC, including on a short final attempt.
        until = current_deadline()
        wait = 20 if until is None else min(20, until - time.monotonic())
        if wait <= 0 or not slots.acquire(blocking=False):
            raise TimeoutError("No time or capacity left for lease timer DNS resolution.")
        try:
            threading.Thread(target=run, daemon=True, name="timer-dns").start()
        except BaseException:
            slots.release()
            raise
        return reply.result(timeout=wait)

    socket.getaddrinfo = lookup
    try:
        yield
    finally:
        socket.getaddrinfo = resolve


@contextmanager
def long_work():
    """A repair or an output copy that a short check started gets its own deadline, in the timer only. The budget of the
    check stands still meanwhile. Else its last step, which admits the repaired lease, would come too late each time."""
    if not _in_timer:
        yield
        return
    begun = time.monotonic()
    progress = compute_record.waiting.get()
    if progress is not None:
        progress["protected"] = begun + REPAIR_BUDGET_S
    try:
        with own_deadline(begun + REPAIR_BUDGET_S):
            yield
    finally:
        if progress is not None:
            progress.pop("protected", None)
        extend_deadline(time.monotonic() - begun)


def spawn(home):
    # Check the same profile-wide lock held by run(), across installations.
    # Simultaneous starts are arbitrated again inside the child before any work.
    if alive(home):
        return None
    options = dict(
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(Path(sys.executable).absolute().parent),
        close_fds=True,
    )
    argv = [sys.executable, "-I", "-m", "dot_bridge.compute_maintenance", str(home.resolve())]
    if os.name != "nt":
        return subprocess.Popen(argv, start_new_session=True, **options)
    flags = NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        # An app can end its whole process job when it closes. The timer has to outlive the app that started it.
        return subprocess.Popen(argv, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **options)
    except OSError:  # The job does not allow it.
        return subprocess.Popen(argv, creationflags=flags, **options)


def start_installed(home):
    """The timer of the installation that a new command would run now."""
    from .install_mcp import launcher_command
    from .release_layout import install_root

    quiet = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    command = launcher_command()
    if os.name == "nt":
        quiet["creationflags"] = NO_WINDOW
        # A held public executable can still start the old interpreter. The private
        # command also runs forward(), so a pinned release keeps its selection.
        with suppress(OSError, ValueError, KeyError):
            root = install_root()
            private = root / "Scripts/dot_bridge.exe"
            if root != Path(sys.prefix) and private.is_file():
                command = str(private)
    try:
        subprocess.run([command, "_lease-timer", str(home.resolve())], timeout=SUCCESSOR_S, **quiet)
    except (OSError, subprocess.SubprocessError):
        pass  # The caller looks whether it runs.


LOOK_AGAIN_S = 60


def look_file(home, worker):
    return home / ".dot_bridge" / "env" / (worker + ".look")


def look_soon(home, worker):
    """A connection to this machine ended by itself. Ask the lease timer to look at it now. Never fails its caller."""
    with suppress(OSError):
        path = look_file(home, worker)
        if path.parent.is_dir():
            path.touch(mode=0o600)


def note(manager, worker, **fields):
    """Store why a visit did not finish, beside whatever holds the lease."""
    from .compute_draft import other_build, state

    try:
        with state(manager, worker, wait=5):
            row = manager.record(worker)
            if row is None or not isinstance(row.get("compute"), dict) or other_build(row):
                return False
            if row.get("state") == "starting":
                return False  # Its creator owns the whole record until the allocation is confirmed.
            timer = row["compute"].get("timer")
            row["compute"]["timer"] = {
                **(timer if isinstance(timer, dict) else {}),
                **fields,
                **(
                    {}
                    if fields.get("skipped", {}).get("reason") == "lease_visit_overdue"
                    else {"noted_at": time.time()}
                ),
            }
            manager._store(worker, row)
            return True
    except (BridgeError, OSError, ValueError):
        return False


def retry_delay(row, count):
    from .compute_draft import service_time

    grant = row["compute"].get("grant")
    left = grant - service_time() if isinstance(grant, (int, float)) else 0
    limit = 60 if 0 < left < 5400 else BACKOFF_S
    return min(limit, 10 * 2 ** min(count - 1, 6))


def next_try(delay, left):
    """How long to wait after a failed renewal: never longer than a third of the time that the lease has left, and in
    its last minute as short as one pass. So the tries go on until the end, whatever the failure was."""
    if left <= 0:
        return delay
    return PASS_S if left <= 60 else max(PASS_S, min(delay, left / 3))


class Renewal(threading.Thread):
    """One grant attempt. Only this lease's check waits for its result."""

    def __init__(self, manager, worker, row, count):
        super().__init__(daemon=True, name="renew-" + worker[-8:])
        self.manager, self.worker, self.row = manager, worker, row
        self.count = count
        self.failed = None
        self.unavailable = False
        self.retry_at = 0
        self.sign_in = None

    def run(self):
        from .compute_admission import unavailable
        from .compute_lifecycle import passes, renew
        from .compute_draft import service_time
        from .compute_errors import RENEWAL_REFUSED_S, RenewalRefused

        manager = self.manager()
        self.sign_in, grant = auth_stamp(manager.home), None
        try:
            # A try that hangs must not use up the time of the next ones. A good one took 6 to 12 s, so a slow service
            # gets TRY_S, or all that is left.
            grant = self.row["compute"].get("grant")
            left = grant - service_time() if isinstance(grant, (int, float)) else 0
            budget = min(RENEW_BUDGET_S, max(TRY_S, left / 3), left) if left > 0 else RENEW_BUDGET_S
            with request_deadline(time.monotonic() + budget):
                renew(manager, self.worker, None, VISIT_WORK_S)
        except Exception as exc:  # noqa: BLE001 - retry this lease independently of its check
            self.failed = dict(step="renewal", **Visits.reason(exc))
            refused = isinstance(exc, RenewalRefused)
            self.unavailable = unavailable(exc) and not refused
            delay = RENEWAL_REFUSED_S if refused else retry_delay(self.row, self.count)
            if passes(exc, self.row["compute"].get("grant") or 0):
                self.failed["passing"] = True
            if self.failed["reason"] == "reauth_required":
                delay = BACKOFF_S
                if mark := revoked_sign_in(manager.home, asking=True):
                    self.failed["since"] = mark.get("since")
            left = grant - service_time() if isinstance(grant, (int, float)) else 0
            self.retry_at = time.time() + next_try(delay, left)
            note(manager, self.worker, failed=self.failed)
            if monitor := getattr(manager, "contract_monitor", None):
                monitor.failed.set()


class Visits:
    """The visits of one timer process. `manager` makes a fresh lease manager for each thread."""

    def __init__(self, manager, monitor=None):
        self.manager, self.monitor = manager, monitor
        self.threads, self.started, self.due, self.failures = {}, {}, {}, {}
        self.renewals, self.calm_at = {}, 0
        self.ended = {}  # The looks at machines whose lease ended (compute_revive).
        self.progress = {}
        self.last_look = self.written_look = None  # See mark_look.
        self.home = None  # Known since the first look at the leases.
        self.looked = {}
        self.asked = set()  # Leases whose connection ended just now (look_soon).
        self.next_comparison = 0.0
        self.outage = None  # Since when the service restarts machines of this home, one after the other.
        self.signed_out = {}  # Leases that wait for a new sign-in: the auth.json that the service refused.

    def mark_look(self, leases, now):
        """Keep the last view before a gap, also if the timer runs again before `compute back`.

        Written when the leases or a grant changed or a gap begins, and otherwise once in MARK_S, because each write
        goes to the disk. This process knows its own last pass, and a later one only what was written."""
        import json
        from .compute_draft import service_time
        from .compute_session import alias_of
        from .fileio import atomic_write_text, read_shared

        if not leases or not self.home:
            return
        path = self.home / ".dot_bridge/env/last-look.json"
        if not path.parent.is_dir():
            return
        if self.last_look is None:
            self.last_look = {}
            with suppress(OSError, ValueError, RecursionError):
                saved = json.loads(read_shared(path))
                if isinstance(saved, dict) and type(saved.get("local")) in (int, float):
                    self.last_look = dict(saved, within=MARK_S + PASS_S)
        previous = self.last_look
        machines = {}
        for handle, row in leases.items():
            member = row["compute"]
            if row.get("state") == "running":
                machines[handle] = dict(name=alias_of(member) or handle, grant=member.get("grant"))
        mark = dict(local=now, at=service_time(now), machines=machines, within=PASS_S)
        if previous:
            # Allow a delayed pass. A timer that missed three turns may have slept.
            if now - previous["local"] > previous["within"] + 2 * PASS_S or now < previous["local"]:
                mark["before"] = {k: v for k, v in previous.items() if k != "before"}
            elif "before" in previous:
                mark["before"] = previous["before"]
        self.last_look = mark
        written = self.written_look
        if (
            written
            and 0 <= now - written["local"] < MARK_S
            and all(written.get(key) == mark.get(key) for key in ("machines", "before"))
        ):
            return
        atomic_write_text(path, json.dumps(mark, separators=(",", ":")), private=True)
        self.written_look = mark

    def leases(self, records=None):
        from .compute_draft import other_build

        manager = self.manager()
        self.home = manager.home
        if records is None:
            records = manager.records(errors={})
        return {
            worker: row
            for worker, row in records.items()
            if isinstance(row.get("compute"), dict) and "admission" in row["compute"] and not other_build(row)
        }

    def renewal(self, worker, row, now):
        """The attempt of this lease that runs, or that has just begun, or its last failed one."""
        if self.renewal_wanted(worker, row, now):
            self.renew(worker, row)
        return self.renewals.get(worker)

    def renew(self, worker, row):
        previous = self.renewals.get(worker)
        count = previous.count + 1 if previous and previous.failed else 1
        attempt = self.renewals[worker] = Renewal(self.manager, worker, row, count)
        attempt.begun = time.time()
        attempt.start()

    def begin_renewals(self, leases, now):
        """Begin the ones whose turn it is. All of them are due already, hours before the end of their grants."""
        from .compute_draft import service_time

        if mark := pause_mark(self.home):
            leases = {k: v for k, v in leases.items() if k not in mark["handles"]}

        def left(row):
            grant = row["compute"].get("grant")
            return grant - service_time(now) if isinstance(grant, (int, float)) else 0

        def turn(worker):
            """The class of urgency, then who has waited longest for a try, so that failures hold nobody back. At the very
            end the time that is left decides: a lease that was refused once must not wait behind those never tried."""
            time_left, previous = left(leases[worker]), self.renewals.get(worker)
            limit = next((limit for limit in sorted(RENEWAL_PACE) if time_left <= limit), float("inf"))
            waited = previous.begun if previous and limit > LAST_S else 0
            return limit, waited, time_left, worker

        from .compute_lifecycle import profile_lead

        # One read of config.toml for all leases of a pass: a locked file costs most of a second at each read.
        kept = self.home and any("keep" in row["compute"] for row in leases.values())
        setting = profile_lead(self.home) if kept else None
        wanted = sorted(
            turn(worker) for worker, row in leases.items() if self.renewal_wanted(worker, row, now, setting)
        )
        begun, run = (
            0,
            sum(
                attempt.is_alive()
                for key, attempt in self.renewals.items()
                if key in leases and now - attempt.begun <= RENEW_BUDGET_S
            ),
        )
        for limit, _, _, worker in wanted:
            pace = RENEWAL_PACE.get(limit)
            if pace is None:
                if begun or run >= MAX_VISITS or 0 <= now - self.calm_at < CALM_GAP_S:
                    return
                self.calm_at = now
            elif begun >= pace[0] or run >= pace[1]:
                return
            self.renew(worker, leases[worker])
            begun, run = begun + 1, run + 1

    def renewal_wanted(self, worker, row, now, setting=None):
        from .compute_lifecycle import timer_renewal_due

        previous = self.renewals.get(worker)
        if previous and previous.is_alive():
            return False
        # A malformed lease must fail inside its own attempt, never end this profile's timer.
        try:
            due = timer_renewal_due(row, now, VISIT_WORK_S, self.home, setting)
        except (AttributeError, KeyError, TypeError, ValueError):
            due = True
        if not due:
            self.renewals.pop(worker, None)
            return False
        if previous and now < previous.retry_at <= now + BACKOFF_S:
            return (
                previous.failed["reason"] == "reauth_required" and auth_stamp(self.manager().home) != previous.sign_in
            )
        return True

    def active(self):
        return any(t.is_alive() for group in (self.threads, self.renewals, self.ended) for t in group.values())

    def look_at_ended(self, now):
        """Whether a machine whose lease ended still has to be looked at. That keeps the timer for about a minute."""
        from . import compute_revive

        if self.home is None:
            return False
        try:
            names = compute_revive.entries(self.home, strict=True)
        except BridgeError:
            return True  # Only a successful scan can confirm the timer is idle.
        for worker in self.ended.keys() - names:
            if not self.ended[worker].is_alive():
                del self.ended[worker]
        for worker in names:
            if sum(thread.is_alive() for thread in self.ended.values()) >= MAX_VISITS:
                break
            thread = self.ended.get(worker)
            if (
                thread is not None
                and thread.is_alive()
                or not compute_revive.due(compute_revive.entry(self.home, worker) or {}, now)
            ):
                continue
            self.ended[worker] = threading.Thread(
                target=compute_revive.visit, args=(self.manager(), worker), daemon=True, name="ended-" + worker[-8:]
            )
            self.ended[worker].start()
        return bool(names)

    def look(self):
        """Start due visits in least recently visited order. False: no lease is left."""
        from .compute_draft import service_time

        leases = self.leases()
        now, elapsed = time.time(), time.monotonic()
        for worker, refused in tuple(self.signed_out.items()):
            if auth_stamp(self.manager().home) != refused:
                del self.signed_out[worker]
                self.due.pop(worker, None)
        self.requests(leases)
        # Renewals come before the work slots, also those of leases under repair.
        self.begin_renewals(leases, now)
        if self.monitor:
            self.monitor.tick(leases)
        with suppress(AttributeError, KeyError, TypeError, ValueError, OSError, BridgeError):
            self.tell_outage(leases, now)
        if elapsed >= self.next_comparison:
            from .compute_fitness import assess

            self.next_comparison = elapsed + 30
            # A comparison is a hint. A malformed record in it must never end this profile's timer.
            with suppress(AttributeError, KeyError, TypeError, ValueError, OSError, BridgeError):
                with request_deadline(time.monotonic() + PASS_S):
                    assess(self.manager(), leases, now=now)
        # A stuck thread still owns its generation. It must neither be duplicated nor
        # reserve a place indefinitely against a different generation of the same name.
        available = MAX_VISITS
        for worker, thread in self.threads.items():
            if worker not in leases or not thread.is_alive():
                continue
            if elapsed - self.started[worker] < VISIT_BUDGET_S:
                available -= 1
                continue
            progress = self.progress[worker]
            step = progress["step"]
            if progress.get("reported") != step:
                skipped = dict(at=now, reason="lease_visit_overdue", detail=f"Visit still working on {step}.")
                with request_deadline(time.monotonic()):
                    if note(self.manager(), worker, skipped=skipped):
                        progress["reported"] = step
        for worker in sorted(leases, key=lambda key: self.started.get(key, float("-inf"))):
            row = leases[worker]
            thread = self.threads.get(worker)
            if thread is not None and thread.is_alive():
                continue
            if available <= 0 or (
                row.get("state") == "running"
                and compute_record.quiet_deadline(row["compute"]) > service_time(now)
                and not self.manager()._stop_request(worker).exists()
            ):
                continue
            timer = row["compute"].get("timer")
            planned = timer.get("next_due") if isinstance(timer, dict) else None
            # A visit that is planned later than any pause can be: the clock of this PC went back.
            if now < self.due.get(worker, 0) <= now + BACKOFF_S or (
                worker not in self.asked
                and row.get("state") == "running"
                and not self.failures.get(worker)
                and isinstance(planned, (int, float))
                and now < planned <= now + 30
            ):
                continue
            self.started[worker] = elapsed
            self.progress[worker] = {"step": "starting the visit"}
            self.threads[worker] = threading.Thread(
                target=self.tracked_visit,
                args=(worker, row, self.renewals.get(worker)),
                daemon=True,
                name="lease-" + worker[-8:],
            )
            self.threads[worker].start()
            available -= 1
        for worker in (self.threads.keys() | self.renewals.keys()) - leases.keys():
            if not any(group[worker].is_alive() for group in (self.threads, self.renewals) if worker in group):
                self.asked.discard(worker)
                with suppress(OSError):
                    look_file(self.home, worker).unlink()
                for record in (
                    *(self.threads, self.renewals, self.started, self.due, self.failures, self.signed_out),
                    self.looked,
                    self.progress,
                ):
                    record.pop(worker, None)
        # A full volume or a damaged record must never stop renewal.
        with suppress(OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            self.mark_look(leases, now)
        return self.look_at_ended(now) or bool(leases) or self.active()

    def requests(self, leases):
        """A connection to a machine broke (look_soon). Look at once, and once more after a minute, so that the feed says
        within 2 minutes that contact is lost."""
        for worker in leases if self.home else ():
            with suppress(OSError):
                path = look_file(self.home, worker)
                broke = path.stat().st_mtime
                again = time.time() - broke
                if 0 <= again < LOOK_AGAIN_S and self.looked.get(worker) == broke:
                    continue
                thread = self.threads.get(worker)
                if thread is not None and thread.is_alive():
                    continue
                if self.looked.get(worker) == broke or not 0 <= again < LOOK_AGAIN_S:
                    path.unlink()
                self.looked[worker] = broke
                self.asked.add(worker)
                self.due.pop(worker, None)

    def tell_outage(self, leases, now):
        """One event for all machines that the service restarts in one wave, beside the ones of each machine."""
        from datetime import UTC, datetime

        from .compute_machine import OUTAGE_MACHINES, restarted_together
        from .events import publish

        hit = restarted_together(leases, now)
        if self.outage is None and len(hit) < OUTAGE_MACHINES:
            return
        home = self.home
        if hit:
            started = min(since for since, _ in hit.values())
            if self.outage is None:
                start = datetime.fromtimestamp(started, UTC).isoformat()
                publish(home, "service.outage", "machines", len(hit), since=start)
            self.outage = min(started, self.outage or started)
        else:
            start = datetime.fromtimestamp(self.outage, UTC).isoformat()
            publish(home, "service.outage_ended", "machines", since=start)
            self.outage = None

    def tracked_visit(self, worker, row, renewal):
        token = compute_record.waiting.set(self.progress[worker])
        try:
            self.visit(worker, row, renewal)
        finally:
            compute_record.waiting.reset(token)

    def visit(self, worker, row, renewal):
        from .compute_draft import CONTAINER_STOPPED
        from .compute_lifecycle import must_renew_first, out_of_reach

        manager = self.manager()
        if worker in self.asked:
            self.asked.discard(worker)
            manager.look_closely = True
        failed, waiting, put_off = None, False, False
        sign_in = auth_stamp(manager.home)
        try:
            if renewal is not None:
                compute_record.step("waiting for renewal")
                if renewal.is_alive():
                    renewal.join(RENEW_BUDGET_S)
                if renewal.is_alive():
                    note(
                        manager,
                        worker,
                        failed=dict(
                            at=time.time(),
                            step="renewal",
                            reason="renewal_overdue",
                            detail="Renewal has not answered. The timer will check again.",
                        ),
                    )
                    self.due[worker] = time.time() + PASS_S
                    return
                failed = renewal.failed
                put_off = renewal.unavailable and must_renew_first(manager, worker, VISIT_WORK_S)
            if not put_off:
                with request_deadline(time.monotonic() + VISIT_BUDGET_S):
                    try:
                        if row["compute"].get("fleet"):
                            from .compute_fleet import recover_rejection

                            recover_rejection(manager, worker, row)
                        compute_record.step("taking the lease lock")
                        manager._check_lease(worker, row, wait=LOCK_WAIT_S)
                    except compute_record.LeaseBusy as exc:
                        if (exc.work or {}).get("action") != "saving work":
                            raise
                        from .compute_machine import observe

                        note(manager, worker, skipped=dict(at=time.time(), reason="lease_busy", holder="saving work"))
                        current = manager.record(worker)
                        if current and current.get("compute"):
                            observe(manager, worker, current, read_only=True)
                        self.due[worker] = time.time() + PASS_S
                        return
        except HandedOver:
            return
        except Timeout as exc:
            # Another command works on the lease. Say so, and look again soon.
            who = describe(getattr(exc, "work", None))
            note(manager, worker, skipped=dict(at=time.time(), reason="lease_busy", holder=who))
            self.due[worker] = time.time() + PASS_S
            return
        except Exception as exc:  # noqa: BLE001 - one lease never ends the timer
            failed = dict(step="check", **self.reason(exc))
            waiting = (getattr(exc, "details", None) or {}).get("reason") == CONTAINER_STOPPED
            if out_of_reach(exc):
                failed["contact_lost"] = True
                # The service itself says so. Without its word it can be the network of this PC.
                if waiting or failed["reason"] == "cloud_env_offline":
                    failed["stopped"] = True
        if failed is None:
            self.failures.pop(worker, None)
            self.due.pop(worker, None)
            return
        if failed["reason"] == "reauth_required":
            if mark := revoked_sign_in(manager.home, asking=True):
                failed["since"] = mark.get("since")
            note(manager, worker, failed=failed)
            # Only a new sign-in helps, and `look` sees it at once. The long pause is for a refusal that ends by itself.
            self.failures[worker] = 1
            self.signed_out[worker] = sign_in
            self.due[worker] = time.time() + BACKOFF_S
            return
        note(manager, worker, failed=failed)
        if waiting:
            # The outputs are copied as soon as the container is back. That wait has its own end (has_ended).
            self.failures.pop(worker, None)
            self.due[worker] = time.time() + RECHECK_S
            return
        count = self.failures[worker] = self.failures.get(worker, 0) + 1
        delay = retry_delay(row, count)
        self.due[worker] = time.time() + (min(delay, LOST_S) if failed.get("contact_lost") else delay)

    @staticmethod
    def reason(exc):
        from .compute_errors import stderr_detail

        code = getattr(exc, "code", type(exc).__name__)
        # The command at the end of a sign-in message has the path of the profile.
        limit = 400 if code == "reauth_required" else 200
        text = stderr_detail(str(exc))[:limit] if isinstance(exc, BridgeError) else type(exc).__name__
        from .compute_disturbance import kind

        return dict(at=time.time(), reason=code, detail=text, **({"service_kind": key} if (key := kind(exc)) else {}))


def problem_text(timer):
    """The last thing that kept the timer from this lease, if it is newer than its last full check."""
    entries = [e for e in ((timer or {}).get("skipped"), (timer or {}).get("failed")) if isinstance(e, dict)]
    entries = [e for e in entries if e.get("at", 0) > ((timer or {}).get("last_tick") or 0)]
    if not entries:
        return None
    last = max(entries, key=lambda e: e["at"])
    if last.get("holder"):
        return f"skipped at {clock_text(last['at'])}, busy with: {last['holder']}"
    if last.get("since"):
        return f"signed out since {last['since']}, goes on by itself after a new sign-in: {last.get('detail')}"
    return f"failed at {clock_text(last['at'])}: {last.get('detail') or last.get('reason')}"


class Home:
    """The folder that this timer serves. It can be deleted, or replaced by another one, during a long visit."""

    def __init__(self, lock):
        self.lock = Path(lock.lock_file)
        self.own = self.lock.stat()
        self.leases = self.lock.with_name("leases.json")
        self.had_leases = self.leases.exists()
        self.missed = 0

    def gone(self):
        try:
            if self.had_leases:  # Windows keeps the open lock file when the rest of the folder is deleted.
                self.leases.stat()
            here = os.path.samestat(self.own, self.lock.stat())
        except (FileNotFoundError, NotADirectoryError):
            here = False
        except OSError:
            return False  # Unreadable is not deleted.
        self.missed = 0 if here else self.missed + 1
        return self.missed >= GONE_LOOKS


class Program:
    """The program of this timer, and whether an update has replaced it."""

    def __init__(self, predecessor=None):
        from . import distribution

        self.own = self.seen = distribution.program_files()
        build = distribution.running_build()
        self.returned = bool(build) and (predecessor or {}).get("build") == build
        self.again = 0
        if self.returned:
            self.selection = self.target()

    @staticmethod
    def target():
        from .release_layout import install_root, selected, VERSIONS

        with suppress(OSError, ValueError, KeyError):
            root = install_root()
            return root, selected(root / VERSIONS)
        return None

    def replaced(self):
        """Two equal looks, because an update writes its files one after the other."""
        from . import distribution

        try:
            now = distribution.program_files()
        except OSError:
            now = None
        settled, self.seen = now is not None and now == self.seen, now
        return (
            settled
            and time.monotonic() >= self.again
            and (
                now != self.own
                or ((not self.returned or self.target() != self.selection) and not distribution.is_selected())
            )
        )


def hand_over(home, lock, visits, *, restart=False):
    """Let the new program take the leases. False: a visit cannot end now, or no new timer came."""
    leaving.set()
    try:
        until = time.monotonic() + HAND_OVER_S
        while not restart and visits.active():
            if time.monotonic() >= until:
                return False
            time.sleep(0.2)
        if restart:
            # A concurrent check may already be replacing us. Do not overwrite its decision.
            try:
                with compute_record.LeaseFileLock(str(restart_path(home)) + ".lock", timeout=0, mode=0o600):
                    record_restart(home, os.getpid())
            except (OSError, Timeout, ValueError, KeyError, TypeError):
                return False
        lock.release()
        if restart:
            try:
                spawn(home)
            except OSError:
                try:
                    lock.acquire()
                except Timeout:
                    return True
                return False
        else:
            start_installed(home)
        until = time.monotonic() + SUCCESSOR_S
        while time.monotonic() < until:
            if alive(home):
                # Keep our note until the successor has read it under the lock and written its own.
                owner = holder(lock.lock_file)
                if not owner or owner.get("pid") != os.getpid():
                    return True
            time.sleep(0.2)
        try:
            lock.acquire()
        except Timeout:
            return True
        return False
    finally:
        leaving.clear()


def look_again(home):
    """Start a timer if this program can read a machine of the home, or if nobody can tell.

    After the end of the last timer: a start that stored its lease meanwhile found the lock taken and started none. And
    for the timer of another installation that hands over. Machines that only that one can read stay with it."""
    try:
        from .compute_revive import entries

        left = Visits(lambda: Environments(home, None, None)).leases() or entries(home, strict=True)
    except BridgeError:
        left = True  # Nobody knows. A new timer looks for itself.
    if left:
        spawn(home)


def prepare_handover(manager):
    """Reserve the legacy grant checks before a later emergency can fill the journal."""
    if not manager.path.is_file():
        return
    try:
        with manager.lock.acquire(timeout=0):
            rows = manager._read_lease_map()
            changed = False
            for worker, row in rows.items():
                member = row.get("compute") if isinstance(row, dict) else None
                if not isinstance(member, dict) or member.get("generation") != worker:
                    continue
                if compute_record.align_running_allocation(row):
                    changed = True
                ready = compute_record.for_released_timers(row)
                if ready is not row:
                    rows[worker] = ready
                    changed = True
            if changed:
                manager._save(rows)
            return rows, manager.path.stat()
    except (OSError, Timeout, BridgeError):
        # A busy or full journal must not prevent this timer's urgent renewal.
        return


def run(home):
    global _in_timer
    if not (home / ".dot_bridge/env").is_dir():
        return  # Taking the lock would create the folder of a deleted home again.
    lock, idle = timer_lock(home), False
    try:
        lock.acquire()
    except Timeout:
        return
    try:
        from .asb import AsbClient
        from .backend import DotsBackendClient
        from .compute_draft import SCHEMA
        from .distribution import running_build

        _in_timer = compute_record.in_timer = True
        auth = AuthManager(home)
        predecessor = holder(lock.lock_file)
        own = noted(lock.lock_file, "lease timer", schema=SCHEMA, version=__version__, build=running_build())
        with own, DotsBackendClient(auth) as backend, AsbClient(auth) as asb:
            from .service_drift import Monitor

            monitor = Monitor(home, asb)

            def manager():
                envs = Environments(home, backend, asb)
                envs.contract_monitor = monitor
                return envs

            visits = Visits(manager, monitor)
            snapshot = prepare_handover(visits.manager())
            readable, empty = time.monotonic(), 0
            files, program = Home(lock), Program(predecessor)
            while not files.gone():
                restart = time.monotonic() >= program.again and restart_due(home, visits)
                if restart or program.replaced():
                    if hand_over(home, lock, visits, restart=restart):
                        if restart:
                            from .compute_autostart import log

                            log(home, "Replaced the silent lease timer after more than 15 minutes without a visit.")
                        return
                    files, program.again = Home(lock), time.monotonic() + HAND_OVER_AGAIN_S
                try:
                    empty = 0 if visits.look() else empty + 1
                    if snapshot:
                        from .compute_history import seed_existing

                        threading.Thread(
                            target=seed_existing, args=(visits.manager(), *snapshot), daemon=True, name="lease-history"
                        ).start()
                        snapshot = None
                    compute_notify.poll(home, visits)
                    if empty >= EMPTY_LOOKS:
                        from .compute_autostart import settle_quietly

                        idle = True
                        settle_quietly(home)
                        return
                    readable = time.monotonic()
                except BridgeError:
                    # The lease map could not be read. Nothing is known about the leases, so nothing is changed.
                    if time.monotonic() - readable > UNREADABLE_S:
                        return
                time.sleep(PASS_S)
    finally:
        _in_timer = compute_record.in_timer = False
        lock.release()
        if idle:
            look_again(home)


if __name__ == "__main__":
    # The other modules import this one by its name. Run that copy, or they never see `_in_timer`.
    from dot_bridge.compute_maintenance import run as run_timer

    with bounded_dns():
        run_timer(Path(sys.argv[1]))
