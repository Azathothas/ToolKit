# SPDX-License-Identifier: 0BSD
"""A machine that this PC ended stays ended.

The service takes a renewal for a deleted machine, too. Its end still lies in the future, and the same machine then runs
again with a new grant (measured on 31 December 2026). A renewal can be on its way while a command or the timer ends the
machine, and then nobody has a record of the machine that runs and costs.

So the one who ends it waits for a renewal that was sent, and the lease timer looks at the ended machine three times:
after 5 seconds and at two later visits. If it runs, the timer ends it again. The receipt in env/released names the
machine, and env/ended has one small file for each look that is open."""

import json
import threading
import time
from contextlib import contextmanager, suppress
from contextvars import copy_context

from filelock import Timeout

from .cloud_env import PHASE_STOPPED
from .compute_draft import FAILURES, absent, check_binding, context, field, identity, require, side_lock
from .compute_record import clock_text, step
from .env_access import _HANDLE
from .errors import AsbRpcError, BridgeError
from .fileio import atomic_write_text, read_shared

FIRST_LOOK_S = 5
NEXT_LOOK_S = 30
LOOKS = 3
FAILED_LOOK_S = 60
# A request waits at most 20 s for its answer. Later it can still arrive, and the looks find that.
SENT_S = 30
GRANT_S = 6 * 3600  # The longest grant: a machine that nobody could ask about has ended by then.
LISTED = 8  # `compute list` asks for so many of the last ended machines, all at once.
_list_slots = threading.BoundedSemaphore(LISTED)
RUNS_AGAIN = "ended_machine_runs"
ENDED_AGAIN = "machine_ended_again"
IDENTITY = ("environment_id", "draft_id", "environment_config_id", "account")


# --- a renewal that is on its way ---------------------------------------------------------------------------


@contextmanager
def sending(manager, worker):
    """Held while a renewal is asked for and read back. It never waits: the journal names a second sender."""
    lock = side_lock(manager, worker, "renewal", wait=0)
    try:
        lock.acquire()
    except (Timeout, OSError):
        lock = None  # Another renewal runs, or the volume is full. Neither may hold a renewal back.
    try:
        yield
    finally:
        if lock is not None:
            lock.release()


def on_its_way(member):
    """The journal names a request that has no answer yet and can still arrive."""
    sent = member.get("renewal") or {}
    return bool(
        sent.get("dispatched")
        and "verified_grant" not in sent
        and ("failure_type" not in sent or sent.get("unanswered"))
        and 0 <= time.time() - sent.get("attempt_at", 0) < SENT_S
    )


def wait_for_renewal(manager, worker, row):
    """Right before the discard. The stored state already keeps every new renewal from being sent."""
    from .compute_lifecycle import grant_deadline
    from .upstream import current_deadline

    until, read_at = time.monotonic() + SENT_S, 0
    while True:
        member = (manager.record(worker) or {}).get("compute") or {}
        try:
            with side_lock(manager, worker, "renewal", wait=0):
                free = True
        except Timeout:
            free = False
        except OSError:
            free = True
        if free and not on_its_way(member):
            return
        now = time.monotonic()
        if now >= until:
            return  # Its time is over. The looks of the timer find a machine that it brings back.
        step("waiting for a renewal that was already sent")
        if free and now >= read_at:
            # The answer was lost, or its program ended. A later end shows that the request has arrived.
            read_at = now + 3
            with suppress(*FAILURES):
                if grant_deadline(manager, row) > member["renewal"]["observed_grant"]:
                    return
        limit = current_deadline()
        if limit is not None and time.monotonic() + 1 >= limit:
            raise BridgeError(
                "A renewal of this lease is still on its way. The lease timer ends the machine after it.",
                code="cleanup_pending",
                details={"cleanup_wait": True},
            )
        time.sleep(0.25)


def before_sending(manager, worker, row):
    """Store the identities of the machine beside the record. A program of 0.2.4 that still runs can end the lease now,
    and its receipt does not name the machine that this renewal brings back. Nor does a sender that is killed."""
    with suppress(Exception):  # Whatever it is, it may not hold the renewal back.
        if known := identities(row):
            now = time.time()
            _write(
                manager,
                worker,
                {"machine": known, "sent": now, "since": now, "due": now + SENT_S, "left": LOOKS},
            )


def after_sending(manager, worker, answered):
    """The lease ended here while this renewal was on its way, for example in a PC that slept: look at it again."""
    with suppress(Exception):  # Whatever it is, it may not hold the renewal back.
        row = manager.record(worker)
        if row is not None:
            if answered and not row.get("release_pending"):
                _write(manager, worker, None)  # The record names the machine.
            return
        if machine(manager.home, worker):
            arm(manager, worker)
            from .compute_maintenance import ensure_for_leases

            ensure_for_leases(manager)


# --- what is known of an ended machine ----------------------------------------------------------------------


def folder(home):
    return home / ".dot_bridge" / "env" / "ended"


def identities(row):
    """For the receipt of the release: what ends this machine later. No key and no name of an account."""
    member = row.get("compute")
    if not isinstance(member, dict) or not all(identity(row.get(key)) for key in IDENTITY):
        return None
    from .compute_session import alias_of

    return {**{key: row[key] for key in IDENTITY}, "name": alias_of(member)}


def receipt(home, worker, *, strict=False):
    try:
        found = json.loads(read_shared(home / ".dot_bridge" / "env" / "released" / worker))
    except (FileNotFoundError, ValueError):
        return {}
    except OSError:
        if strict:
            raise
        return {}
    return found if isinstance(found, dict) else {}


def machine(home, worker, *, strict=False):
    """The identities in the receipt, or None: releases before 0.2.5 stored none."""
    for source in (receipt, entry):
        found = (source(home, worker, strict=strict) or {}).get("machine")
        if isinstance(found, dict) and all(identity(found.get(key)) for key in IDENTITY):
            return found
    return None


def entry(home, worker, *, strict=False):
    """The open looks at this machine, or None."""
    try:
        found = json.loads(read_shared(folder(home) / worker))
        return found if isinstance(found, dict) else {}
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        if strict:
            raise
        return {}
    except ValueError:
        return {}


def entries(home, *, strict=False):
    try:
        return sorted(path.name for path in folder(home).iterdir() if _HANDLE.fullmatch(path.name))
    except FileNotFoundError:
        return []
    except OSError as exc:
        if strict:
            raise BridgeError("Cannot read pending lease checks. Check access to the ended lease directory.") from exc
        return []


def _write(manager, worker, found, *, expected=...):
    """A service observation may finish after a sender rearmed the checks."""
    home = manager.home
    with manager.lock:
        if expected is not ... and entry(home, worker, strict=True) != expected:
            return False
        if found is None:
            (folder(home) / worker).unlink(missing_ok=True)
        else:
            from .profile_paths import make_directory

            make_directory(folder(home), exist_ok=True)
            atomic_write_text(folder(home) / worker, json.dumps(found), private=True)
        return True


def arm(manager, worker, *, listed=False):
    now = time.time()
    with manager.lock:
        found = entry(manager.home, worker, strict=True) or {}
        if listed and (found.get("runs") or found.get("left") == LOOKS):
            return  # Repeated listings must not postpone or invalidate a pending discard.
        found.pop("check_boot", None)  # A late renewal starts a new observation window.
        _write(manager, worker, {**found, "since": now, "due": now + FIRST_LOOK_S, "left": LOOKS})


def due(found, now):
    """A time that is further away than any pause: the clock of this PC went back."""
    at = found.get("due")
    return not isinstance(at, (int, float)) or not 0 < at - now <= FAILED_LOOK_S


# --- the looks ----------------------------------------------------------------------------------------------


def phase_of(manager, known, timeout=20, *, optional=False):
    """What the service says of the machine, or None if it says nothing clear."""
    if optional and not _list_slots.acquire(blocking=False):
        return None  # Stuck optional reads must not accumulate across listings.
    try:
        return manager.service.status(known["environment_id"], timeout=timeout).get("phase")
    except AsbRpcError as exc:
        if absent(exc):
            return "deleted"
        raise
    finally:
        if optional:
            _list_slots.release()


def lives(phase):
    return identity(phase) and phase not in PHASE_STOPPED and phase not in ("deleting", "stopping", "snapshotting")


def discard(manager, known):
    """End it again. Its draft is still readable by its id, and it proves that the machine is the same one."""
    from .cloud_worker_env import ConfigService

    require(context(manager)["account"] == known["account"], "The account of this profile changed.")
    service = ConfigService(manager.asb)
    config, env, draft = (known[key] for key in ("environment_config_id", "environment_id", "draft_id"))
    wanted = {"environment_config_id": config, "draft_id": draft}
    live = field(service._call("READ_ONBOARDING", wanted), "config")
    info = field(live, "draft")
    require(
        field(live, "is_owner") is True
        and live.get("id") == config
        and env in (field(live, "environment_id"), field(info, "environment_id"))
        and field(info, "id") == draft,
        "The draft of this machine changed.",
    )
    check_binding(live, config, env, draft)
    check_binding(info, config, env, draft)
    revision = int(field(info, "revision"))
    service._call("DISCARD_ONBOARDING", {**wanted, "expected_revision": revision})


def tell(manager, worker, known):
    """Said once for each time that the machine came back."""
    from .compute_autostart import log
    from .events import publish

    publish(manager.home, "lease.revived", known.get("name") or worker)
    with suppress(OSError):
        log(manager.home, f"{text(worker)} The bridge ends it again.")


def text(worker):
    return f"The machine of the ended lease {worker} runs again at the service and costs."


def look(manager, worker):
    """One look. Returns "deleted", RUNS_AGAIN after another discard, or None if nobody could tell.

    What keeps the discard from the machine is raised. The look stays open then."""
    with side_lock(manager, worker, "ended"):
        home, now = manager.home, time.time()
        known, original = machine(home, worker, strict=True), entry(home, worker, strict=True)
        found = dict(original or {})
        row = manager.record(worker)
        if known and row and row.get("release_pending"):
            return None  # The release armed these checks before removing the active row.
        if row is not None and 0 <= now - (found.get("sent") or 0) < SENT_S:
            return None  # A renewal is on its way, and another program can still remove the record.
        if known is None or row is not None:
            _write(manager, worker, None, expected=original)
            return None
        from .replay import _boot_id

        boot, tick = _boot_id(), time.monotonic()
        if found.get("check_boot") != boot or not isinstance(found.get("check_tick"), (int, float)):
            found.update(check_boot=boot, check_tick=tick)
        found.setdefault("since", now)
        try:
            phase = phase_of(manager, known)
            if lives(phase):
                found["check_tick"] = tick  # A positive observation rules out inferred expiry.
                if not found.get("runs"):
                    # Stored before the discard, so that the lists say it even if that fails.
                    found.update(runs=now, since=now, due=now + FAILED_LOOK_S, left=LOOKS)
                    if not _write(manager, worker, found, expected=original):
                        return None
                    original = found.copy()
                    tell(manager, worker, known)
                discard(manager, known)
                found.update(ended=found.get("ended", 0) + 1, due=now + FIRST_LOOK_S, left=LOOKS)
                found.pop("why", None)
                _write(manager, worker, found, expected=original)
                return RUNS_AGAIN
        except Exception as exc:  # noqa: BLE001 - whatever it is, the next look must not come at once
            if tick - found["check_tick"] > GRANT_S:
                _write(manager, worker, None, expected=original)
            else:
                from .compute_errors import stderr_detail

                found.update(due=now + FAILED_LOOK_S, why=stderr_detail(str(exc))[:200])
                _write(manager, worker, found, expected=original)
            raise
        if phase not in PHASE_STOPPED:
            found["due"] = now + NEXT_LOOK_S  # It is being ended, or the answer says nothing.
            if tick - found["check_tick"] > GRANT_S:
                found["left"] = 0
        else:
            found.pop("runs", None)
            left = found.get("left")
            found.update(left=(left if type(left) is int else 1) - 1, due=now + NEXT_LOOK_S)
        _write(manager, worker, found if found.get("left", 0) > 0 else None, expected=original)
        return "deleted" if phase in PHASE_STOPPED else None


def visit(manager, worker):
    """For the timer: a failure is in the file, and the next look comes by itself."""
    from .upstream import request_deadline

    with suppress(Exception), request_deadline(time.monotonic() + 90):
        look(manager, worker)


# --- what the commands say ----------------------------------------------------------------------------------


def status(manager, worker, out):
    """`compute status` of an ended lease. True: its machine runs again."""
    known, found = machine(manager.home, worker), entry(manager.home, worker)
    if known is None:
        return False
    if not (found or {}).get("runs"):
        return False
    why = f" The last try to end it failed: {found['why']}" if found.get("why") else ""
    out.update(
        state="degraded",
        reason=RUNS_AGAIN,
        detail=f"{text(worker)} Seen since {clock_text(found['runs'])}.{why} End it with the next command.",
        next_argv=[*out["next_argv"][:-1], "down", worker],
    )
    return True


def down(manager, worker, out):
    """`compute down` of an ended lease: ask whether its machine runs, and end it. Returns the exit code."""
    if machine(manager.home, worker, strict=True) is None:
        return 0
    try:
        observed = look(manager, worker)
        if observed != RUNS_AGAIN:
            if observed is None and status(manager, worker, out):
                out.update(
                    state="pending",
                    detail="The service has not confirmed the revived machine stopped. Retry compute down.",
                )
                return 1
            return 0
        manager._wait(machine(manager.home, worker)["environment_id"], starting=False)
        found = entry(manager.home, worker)
        if found is not None:
            _write(manager, worker, {k: v for k, v in found.items() if k != "runs"}, expected=found)
    except Exception as exc:  # noqa: BLE001 - the lease itself ended before
        from .lease_space import WRITE_ERRORS

        if isinstance(exc, OSError) and exc.errno in WRITE_ERRORS:
            out.update(
                state="pending",
                reason="lease_journal_failed",
                detail="The lease journal failed during cleanup. Its end is unconfirmed. Repair the volume and retry.",
                next_argv=[*out["next_argv"][:-1], "down", worker],
            )
            return 1
        if status(manager, worker, out):
            out["state"] = "pending"
            return 1
        out["detail"] = f"The lease ended before. Its machine was not looked at now ({type(exc).__name__})."
        return 0
    finally:
        from .compute_maintenance import ensure_for_leases

        ensure_for_leases(manager)
    out.update(
        reason=ENDED_AGAIN,
        detail=f"The machine of the ended lease {worker} ran again at the service. It was ended again.",
    )
    return 0


class Listing:
    """The ended machines that run again, for `compute list`.

    It asks about those whose end is still open, all at once and beside the requests of the listing itself. The listing
    takes the answers that are there when its own are, and never waits for another one: the timer looks at the same
    machines, and what it finds is in their files."""

    def __init__(self, manager, account, leases, *, offline):
        self.manager, self.home, self.phases = manager, manager.home, {}
        for worker, known in () if offline or not account else self.unconfirmed(account, leases):
            # A daemon: an answer that never comes must not hold the end of the program.
            threading.Thread(
                target=copy_context().run, args=(self.ask, worker, known), name="ended-check", daemon=True
            ).start()

    def ask(self, worker, known):
        with suppress(Exception):  # A hint. It must not take the listing away.
            self.phases[worker] = phase_of(self.manager, known, 5, optional=True)

    def unconfirmed(self, account, leases):
        """The last ended ones with an open look. A lease on record can have such a file while a renewal is sent."""
        found = []
        for worker in entries(self.home):
            if worker not in leases and (known := machine(self.home, worker)) and known["account"] == account.name:
                since = (entry(self.home, worker) or {}).get("since")
                found.append((since if isinstance(since, (int, float)) else 0, worker, known))
        found.sort(key=lambda item: item[:2], reverse=True)
        return [(worker, known) for _, worker, known in found[:LISTED]]

    def running(self):
        """(handle, name) of each one."""
        seen = {worker for worker in entries(self.home) if (entry(self.home, worker) or {}).get("runs")}
        needs_timer = False
        for worker, phase in dict(self.phases).items():
            with suppress(Exception):  # A hint. It must not take the listing away.
                if lives(phase) and self.manager.record(worker) is None:
                    seen.add(worker)  # A failed journal write cannot undo a service observation.
                    arm(self.manager, worker, listed=True)
                    needs_timer = True
                elif phase in PHASE_STOPPED:
                    seen.discard(worker)
        if needs_timer:
            from .compute_maintenance import ensure_for_leases

            ensure_for_leases(self.manager)
        return [(worker, (machine(self.home, worker) or {}).get("name") or worker) for worker in sorted(seen)]
