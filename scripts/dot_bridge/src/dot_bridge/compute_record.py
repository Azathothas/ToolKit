# SPDX-License-Identifier: 0BSD
"""One lease record for several writers at once, and the work lock of a lease.

A lease has two locks. The state lock is held for milliseconds, to decide on the stored record and to store the
result: logins, status, extend and keep use only this one. The work lock is held for a whole repair, certification,
checkpoint or retirement, so that only one of them runs. Its holder writes down what it does and since when, and
everybody who has to wait can name it.

The holder of the work lock keeps its own copy of the record for minutes while the others store proofs, tickets and
new deadlines. LeaseRow remembers the stored version it came from, so both sides are merged instead of lost.
"""

import json
import os
import stat
import threading
import time
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

from filelock import Timeout

from .profile_locks import FileLock
from . import compute_network
from .fileio import read_shared
from .upstream import current_deadline

# A change of one of these means another lease, another allocation or another certified listener. An operation that
# sampled the record before such a change has to start again.
FENCED = frozenset(
    {
        "schema",
        "class",
        "generation",
        "context",
        "publication",
        "reservation",
        "request",
        "response",
        "ssh",
        "host_ssh",
        "uml_identity",
        "workspace_id",
    }
)
_NONE = object()
_PLAIN = frozenset({str, int, float, bool, type(None)})


def copied(value):
    """`deepcopy` of what json.loads returns, several times as fast: every read of the leases copies each record."""
    kind = type(value)
    if kind is dict:
        return {key: item if type(item) in _PLAIN else copied(item) for key, item in value.items()}
    if kind is list:
        return [item if type(item) in _PLAIN else copied(item) for item in value]
    return value if kind in _PLAIN else deepcopy(value)


class LeaseRow(dict):
    """A stored lease record together with the version that the store held when it was read."""

    def __init__(self, data):
        super().__init__(data)
        self.rebase()

    def rebase(self):
        self.base = copied(dict(self))


def align_running_allocation(row):
    """Released timers use create_at + ttl_seconds. Pending creates still need the local dispatch time."""
    from .compute_draft import other_build

    if row.get("state") != "running" or other_build(row):
        return False
    allocated = row["compute"].get("service_allocated_at")
    if type(allocated) in (int, float) and 0 <= allocated <= 253402300799:
        if row.get("create_at") != allocated:
            row["create_at"] = allocated
            return True
    return False


def for_released_timers(row):
    """Reserve a possible emergency dispatch before the journal can fill up.

    Both released timers read the service grant when a dispatch has no verified
    result. An emergency request might leave this PC without another writable
    byte. Preserve the actual receipt alongside that write-ahead instruction.
    """
    from .compute_draft import SCHEMA

    member = row.get("compute") if isinstance(row, dict) else None
    if not isinstance(member, dict) or member.get("schema") != SCHEMA or row.get("state") != "running":
        return row
    # 0.2.0 understands a time-limited keep but predates quiet_until.
    # Preserve a longer explicit keep and the setting to expose after quiet.
    end = quiet_deadline(member)
    keep = member.get("keep")
    if end and (keep is None or isinstance(keep, dict)) and "before_quiet" not in (keep or {}):
        until = (keep or {}).get("until")
        if not keep or keep.get("off") or type(until) in (int, float) and until < end:
            member = {**member, "keep": {"until": end, "set_at": (keep or {}).get("set_at", 0), "before_quiet": keep}}
            row = {**row, "compute": member}
    grant, previous = member.get("grant"), member.get("renewal")
    if "ttl_seconds" not in member or type(grant) not in (int, float) or not 0 < grant <= 253402300799:
        return row
    if previous is not None and not isinstance(previous, dict):
        return row
    attempt = previous or {}
    if attempt.get("dispatched") and attempt.get("observed_grant") == grant and "verified_grant" not in attempt:
        return row
    if "before_emergency" in attempt:
        # A released reader recovered a longer grant and retained our old
        # reservation. Carry forward the receipt, not the obsolete reservation.
        member = recorded_renewal(row)["compute"]
        previous = member.get("renewal")
        if previous is not None and not isinstance(previous, dict):
            return row
        attempt = previous or {}
    reserved = {**attempt, "observed_grant": grant, "dispatched": True, "before_emergency": previous}
    # A possible future dispatch has no retry delay of its own. Retain an
    # earlier delay only if the released timer already applied it to this grant.
    if not attempt.get("dispatched", True) or grant not in (
        attempt.get("observed_grant"),
        attempt.get("verified_grant"),
    ):
        reserved.pop("attempt_at", None)
    reserved.pop("verified_grant", None)
    return {**row, "compute": {**member, "renewal": reserved}}


def recorded_settings(row):
    from .compute_draft import other_build

    if other_build(row):
        return row
    row = recorded_renewal(row)
    member = row["compute"]
    keep = member.get("keep")
    if not isinstance(keep, dict) or "before_quiet" not in keep:
        return row
    member = member.copy()
    if keep["before_quiet"] is None:
        del member["keep"]
    else:
        member["keep"] = keep["before_quiet"]
    return {**row, "compute": member}


def recorded_renewal(row):
    """Expose the real last attempt. A released caller replaces the reservation on dispatch."""
    member = row["compute"]
    attempt = member.get("renewal")
    if not isinstance(attempt, dict) or "before_emergency" not in attempt:
        return row
    member = member.copy()
    if "verified_grant" in attempt:
        member["renewal"] = {key: value for key, value in attempt.items() if key != "before_emergency"}
    elif attempt["before_emergency"] is None:
        del member["renewal"]
    else:
        member["renewal"] = attempt["before_emergency"]
    return {**row, "compute": member}


def _latest(*fields):
    def pick(mine, theirs, before):
        values = [v for v in (mine, theirs) if isinstance(v, dict)]
        return max(values, key=lambda v: max(v.get(f) or 0 for f in fields)) if values else _NONE

    return pick


def _timer(mine, theirs, before):
    # A visit replaces the schedule. A renewal or a busy visit adds a note
    # to the schedule it read, which can already be out of date.
    values = [v for v in (mine, theirs) if isinstance(v, dict)]
    if not values:
        return _NONE
    prior = before if isinstance(before, dict) else {}
    ticks = [v for v in values if v.get("last_tick") != prior.get("last_tick")]
    result = max(ticks or values, key=lambda v: v.get("last_tick", 0)).copy()
    for key in ("failed", "skipped"):
        for v in values:
            note = v.get(key)
            if (
                isinstance(note, dict)
                and note != prior.get(key)
                and note.get("at", 0) >= max(result.get("last_tick", 0), (result.get(key) or {}).get("at", 0))
            ):
                result[key] = note
                result["noted_at"] = max(result.get("noted_at", 0), v.get("noted_at", 0))
    return result


def _tickets(mine, theirs, before):
    mine, theirs, before = (v if isinstance(v, dict) else {} for v in (mine, theirs, before))
    kept = {k: v for k, v in {**theirs, **mine}.items() if k not in before or (k in mine and k in theirs)}
    return kept or _NONE


def _grant(mine, theirs, before):
    values = [v for v in (mine, theirs) if isinstance(v, (int, float))]
    if len(values) < 2:
        return values[0] if values else _NONE
    # A shorter deadline is honoured at once, whoever saw it.
    return min(values) if not isinstance(before, (int, float)) or min(values) < before else max(values)


def _present(mine, theirs, before):
    return next((v for v in (mine, theirs) if v is not _NONE and v), _NONE)


# Fields that a login, status, extend or keep may store beside the holder of the work lock.
RULES = {
    "proof": _latest("wall"),
    "tickets": _tickets,
    "grant": _grant,
    "ttl_seconds": lambda mine, theirs, before: max(v for v in (mine, theirs) if v is not _NONE),
    "keep": _latest("set_at"),
    "renewal": _latest("attempt_at"),
    "timer": _timer,
    "machine": _latest("at"),
    "tls": _latest("at"),
    "network_history": lambda mine, theirs, before: compute_network.history((mine, theirs), time.time()),
    "replaced": _present,
    "restart": _present,
    "stopped_since": _present,
    "host_route": lambda mine, theirs, before: mine,
    # Its binding names the revision, so a proof from before a refusal of the container never holds.
    "host_proof": _latest("wall"),
    "host_revision": lambda mine, theirs, before: max(v for v in (mine, theirs) if v is not _NONE),
    "refusal": _latest("revision"),
    "platform": _latest("at"),
    # Notes for the feed of changes. Each store works them out again from the stored ones, so they never collide.
    "event_state": lambda mine, theirs, before: theirs,
    "first_look_missed_at": _present,
    "deadline_warnings": lambda mine, theirs, before: {
        **(theirs if isinstance(theirs, dict) else {}),
        **(mine if isinstance(mine, dict) else {}),
    },
}


def reconcile(row, stored):
    """Bring what others stored since `row` was read into `row`, in place. False: both cannot hold."""
    base = row.base
    if any(
        stored.get(k, _NONE) not in (base.get(k, _NONE), row.get(k, _NONE))
        for k in {*stored, *base, *row}
        if k != "compute"
    ):
        return False
    mine, theirs, before = (v.get("compute") if isinstance(v.get("compute"), dict) else {} for v in (row, stored, base))
    changes = {}
    for key in {*mine, *theirs, *before}:
        m, t, b = (v.get(key, _NONE) for v in (mine, theirs, before))
        if t in (b, m):
            continue
        if key in FENCED:
            return False
        if m == b:
            changes[key] = t
        elif key in RULES:
            changes[key] = RULES[key](m, t, b)
        elif key != "admission_revision":
            return False
    # A refusal ends every proof and ticket of the revisions before it, whoever stores last.
    ours, others = (v.get("admission_revision", 0) for v in (mine, theirs))
    if ours != others:
        winner = mine if ours > others else theirs
        changes["proof"] = winner.get("proof", _NONE)
        # A refusal of the guest leaves the logins of its container alone. Each of those is bound to `host_revision`.
        host = _tickets(
            *(
                {k: v for k, v in (m.get("tickets") or {}).items() if v.get("kind") == "host"}
                for m in (mine, theirs, before)
            )
        )
        rest = {k: v for k, v in (winner.get("tickets") or {}).items() if v.get("kind") != "host"}
        changes["tickets"] = {**({} if host is _NONE else host), **rest} or _NONE
        changes["admission_revision"] = max(ours, others)
    for key, value in changes.items():
        if value is _NONE:
            mine.pop(key, None)
        else:
            mine[key] = deepcopy(value)
    row.base = copied(dict(stored))
    return True


# --- the work lock ------------------------------------------------------------------------------------------


def quiet_deadline(member):
    """Read an optional quiet deadline from a persisted compute record."""
    until = member.get("quiet_until")
    # The status and event paths also render this value as a UTC date.
    return until if type(until) in (int, float) and 0 < until <= 253402300799 else 0


def clock_text(seconds):
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def soon_text(seconds, now=None):
    """`10:14 UTC (in 6 h)`, for a time of today or tomorrow."""
    minutes = max(1, round((seconds - (time.time() if now is None else now)) / 60))
    span = f"{minutes} min" if minutes < 90 else f"{round(minutes / 60)} h"
    return f"{datetime.fromtimestamp(seconds, UTC):%H:%M} UTC (in {span})"


def other_program(holder):
    """The holder runs another build of dot_bridge than this process, for example the one before an update.

    A build that writes no name for itself is from before this rule. Its timer does not end by itself."""
    from .distribution import running_build

    return bool(holder) and holder.get("build") != running_build()


def describe(holder):
    """`lease check by the timer (process 4120) since 2026-12-25T09:36:12Z, now: portal route`."""
    if not holder:
        return "another process"
    step = f", now: {holder['step']}" if holder.get("step") else ""
    build = ", another build of dot_bridge" if other_program(holder) else ""
    return f"{holder['action']} (process {holder['pid']}{build}) since {clock_text(holder['since'])}{step}"


class LeaseBusy(Timeout):
    """The work lock is taken. Names the holder instead of the lock file."""

    code = "lease_busy"

    def __init__(self, lock_file, holder=None):
        super().__init__(lock_file)
        self.work = holder
        self.details = {"reason": "lease_busy", "retry_after_s": 15, **({"holder": holder} if holder else {})}

    def __str__(self):
        return f"The lease is busy: {describe(self.work)}. Logins, status and extend keep working. Retry shortly."


_current = ContextVar("lease_work", default=None)
waiting = ContextVar("lease_waiting", default=None)  # What a user who waits reads each minute (compute_repeat.minutes).


in_timer = False  # This process is the lease timer. Its notes say so, and only it may be named as one to end.
leaving = threading.Event()  # Only in the lease timer, while it hands its work to the program after an update.


class HandedOver(BaseException):
    """Ends a visit between two steps, like an interrupt. The next program or visit does it again."""


FIRST = ".first.lock"  # Beside the work lock. Whoever holds it waits for the work lock on behalf of a user.
CUT = ".cut.lock"  # The same, and a copy of the outputs may end for it, too.
# A check that nobody asked for, in a program that is not the timer (env_access.ManagedRecovery). It gives way, too.
unasked = ContextVar("lease_check_unasked", default=False)


_probe = threading.Lock()  # Parallel drills in the same visit must never see one another as waiting users.


def boundary(kind=FIRST):
    """Here the timer can give up its check: nothing is half done. It does so for a new program and for a user's
    command that waits. Work that a command does never ends here."""
    work = _current.get()
    if leaving.is_set() and kind == FIRST:
        raise HandedOver
    if not (in_timer or unasked.get()) or work is None or not (asked := work.path.with_suffix(kind)).exists():
        return
    try:
        with _probe, LeaseFileLock(str(asked), timeout=0, mode=0o600):
            return
    except Timeout:
        raise HandedOver from None
    except OSError:
        return  # Nobody can tell. The check goes on, as it did before.


# The longest command of a check that is not cut is the drill of the TLS clients, with its limit of 300 s
# (compute_admission.certification). A copy of the outputs took 18 to 28 s live, and its longest call may take 180 s.
TIMER_STEP_S = 300


@contextmanager
def before_the_timer(work, first, say, cut=None):
    """Hold the work lock for a command of the user. If the timer has it, ask for it and wait for its next boundary.

    `first` is a lock, so a command that dies asks for nothing any more. Two commands both wait, and one after the
    other gets its turn. Another command, or the timer of another build, does not give way: for that one the wait is
    the one of `work`, as before.

    `cut`: the lock that also ends a copy of the outputs, for a command after which the disk can still be read."""
    begun, other, told = time.monotonic(), None, None
    asking = [lock for lock in (first, cut) if lock is not None]
    try:
        while True:
            try:
                # The command asking to cut must also be next for the work, ahead of any later stop.
                if not first.is_locked:
                    try:
                        first.acquire(timeout=1 if told else 0)
                    except Timeout as exc:
                        raise LeaseBusy(exc.lock_file, holder(work.path)) from exc
                work.acquire(timeout=1 if told else 0)
                break
            except LeaseBusy as exc:
                busy, now = exc.work or {}, time.monotonic()
                gives_way = busy.get("timer") and not other_program(busy)
                other = None if gives_way else other or now
                if now - begun >= TIMER_STEP_S or (other is not None and now - other >= work.timeout):
                    raise
            if cut is not None and first.is_locked and not cut.is_locked:
                with suppress(Timeout):
                    cut.acquire(timeout=0)
            text = f"waiting for the {busy.get('action') or 'work of another process'}"
            text += f" ({busy['step']})" if busy.get("step") else ""
            if text != told:
                say(text)
                told = text
    finally:
        for lock in reversed(asking):
            if lock.is_locked:
                lock.release()
    try:
        yield work
    finally:
        work.release()


def step(text, **facts):
    """Say what the work of this thread does now. A waiting `up --resume` shows it."""
    boundary()
    if (now := waiting.get()) is not None:
        now["step"] = text
    if (work := _current.get()) is not None:
        work.write(step=text, **facts)


class _Held:
    """`with lock.acquire():` releases on exit and does not acquire again."""

    def __init__(self, lock):
        self.lock = lock

    def __enter__(self):
        return self.lock

    def __exit__(self, *exc):
        self.lock.release()


class LeaseFileLock(FileLock):
    """Apply the private creation mode to lock files left by older releases, without replacing the lock."""

    def _repair_interrupted_creation(self):
        if not hasattr(os, "O_PATH"):
            return False
        # A creator may die between open(O_CREAT) and fchmod under umask 0777.
        # O_PATH pins even a mode-000 inode. Never reopen the name for chmod.
        try:
            fd = os.open(self.lock_file, os.O_PATH | os.O_NOFOLLOW)
        except FileNotFoundError:
            return True  # A concurrent probe removed this released writer marker. Retry acquisition.
        try:
            info = os.fstat(fd)
            if not (
                stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1 and info.st_size == 0
            ):
                return False
            mode = stat.S_IMODE(info.st_mode)
            if mode == 0:
                os.chmod(f"/proc/self/fd/{fd}", 0o600)
            return mode in (0, 0o600)  # A peer can have just finished the same repair.
        finally:
            os.close(fd)

    def acquire(self, timeout=None, *args, **kwargs):
        # Explicitly unbounded writes publish an invalidation before any subsequent login.
        wait = self.timeout if timeout is None else timeout
        until = current_deadline() if wait >= 0 else None

        def remaining():
            return timeout if until is None else min(wait, max(0, until - time.monotonic()))

        try:
            held = super().acquire(remaining(), *args, **kwargs)
        except PermissionError:
            if not self._repair_interrupted_creation():
                raise
            held = super().acquire(remaining(), *args, **kwargs)
        if os.name == "posix":
            try:
                # Use the descriptor filelock actually locked. Never chmod a replacement, link target or sibling.
                fd = self._context.lock_file_fd
                info = os.fstat(fd)
                if (
                    stat.S_ISREG(info.st_mode)
                    and (
                        info.st_mode & 0o077
                        or stat.S_IMODE(info.st_mode) == 0
                        and info.st_uid == os.geteuid()
                        and info.st_size == 0
                    )
                    and info.st_nlink == 1
                    and os.path.samestat(info, os.stat(self.lock_file, follow_symlinks=False))
                ):
                    os.fchmod(fd, 0o600 if stat.S_IMODE(info.st_mode) == 0 else info.st_mode & 0o600)
            except BaseException:
                self.release()
                raise
        return held


class WorkLock:
    """The lock of one lease's long work. With an action, others can read who holds it and since when."""

    def __init__(self, path):
        self.path = Path(path)
        self.timeout = 0
        self.action = None
        self.lock = LeaseFileLock(str(path), timeout=0, mode=0o600)
        self.outer = None

    @property
    def is_locked(self):
        return self.lock.is_locked

    def acquire(self, timeout=None, **options):
        try:
            self.lock.acquire(timeout=self.timeout if timeout is None else timeout, **options)
        except Timeout as exc:
            raise LeaseBusy(exc.lock_file, holder(self.path)) from exc
        if self.action:
            from .distribution import running_build
            from .worker_plane import _process_start

            pid = os.getpid()
            self.note = dict(
                action=self.action, pid=pid, birth=_process_start(pid), since=time.time(), build=running_build()
            )
            if in_timer:
                self.note["timer"] = True
            self.write()
            self.outer = _current.get()
            _current.set(self)
        return _Held(self)

    def release(self, force=False):
        if self.action:
            _current.set(self.outer)
            with suppress(OSError):
                note_path(self.path).unlink(missing_ok=True)
        self.lock.release(force=force)

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()

    def write(self, **fields):
        from .sessions import _atomic_write_json

        self.note.update(fields)
        with suppress(OSError):  # The note helps others to wait. It never decides about the work.
            _atomic_write_json(note_path(self.path), self.note)


def env_names(home):
    """The names in the folder of the leases, read once for a report of many, or None if nobody can list it."""
    try:
        return frozenset(os.listdir(home / ".dot_bridge" / "env"))
    except FileNotFoundError:
        return frozenset()
    except OSError:
        return None


NOTE = ".work"


def note_path(path):
    return Path(path).with_suffix(NOTE)


@contextmanager
def noted(path, action, **facts):
    """Beside a lock that this process holds: who holds it and since when, for `holder`. Never decides anything."""
    from .fileio import atomic_write_text
    from .worker_plane import _process_start

    pid = os.getpid()
    note = dict(action=action, pid=pid, birth=_process_start(pid), since=time.time(), **facts)
    with suppress(OSError):
        atomic_write_text(note_path(path), json.dumps(note), private=True)
    try:
        yield
    finally:
        with suppress(OSError, ValueError, TypeError, KeyError):
            if json.loads(read_shared(note_path(path)))["pid"] == pid:  # Not that of a successor.
                note_path(path).unlink()


def holder(path):
    """The live holder of a work lock, or None. A note that outlived its process says nothing."""
    from .worker_plane import _process_start

    try:
        note = json.loads(read_shared(note_path(path)))
        started = _process_start(note["pid"])
        if started == "" or (started and note.get("birth") and started != note["birth"]):
            return None
        known = "action pid since step repairing build timer schema version name for_start".split()
        found = {k: note[k] for k in known if k in note}
    except (OSError, ValueError, KeyError, TypeError):
        return None
    try:
        # Windows still knows an ended process while somebody has a handle to it. The lock itself is free then.
        with LeaseFileLock(str(path), timeout=0, mode=0o600):
            return None
    except (Timeout, RuntimeError, OSError):
        return found
