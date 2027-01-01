# SPDX-License-Identifier: 0BSD
"""Which of compute's configurations `compute up` uses, and how it adds one.

Every configuration holds one lease. Without --compute-configuration a start takes the first configuration of this
profile that has
none. Only --add-configuration makes another one, because it stays until somebody deletes it."""

import hashlib
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from contextvars import copy_context
from dataclasses import replace
from itertools import pairwise
from types import SimpleNamespace

from filelock import Timeout

from .profile_locks import FileLock
from .profile_paths import make_directory
from .cloud_worker_env import (
    COMPUTE_CONFIG_NAME,
    COMPUTE_IMAGE_MINUTES,
    ConfigService,
    COMPUTE_IMAGE_S,
    _bind_pending,
    _desired_inbox,
    _pending_record,
    remove_pending,
    _publication_lock_path,
    _snapshot_pending,
    _stage,
    build_spec,
    build_stages,
    cloudenv_command,
    compute_config_name,
    for_start,
    publisher,
    publishing_text,
)
from .compute_errors import ConfirmedRefusal, said
from .compute_record import clock_text, holder, waiting
from .compute_repeat import is_held, phase, steady, take
from .errors import BridgeError, CloudEnvBusyError, ValidationError

ADD_WAIT_S = 2700
BAKE_S = 1800
# The service refuses to give the image of one configuration to another one (tried once, 2026-12-28), so each gets its
# own, side by side.
# How many it allows at a time is not measured. One that it refuses for lack of room is tried again (BUSY_TRIES).
BUILDS_AT_ONCE = 8
BUSY_TRIES = 5
MAX_NUMBER = 9999
STAYS = "A configuration stays until you delete it with dot_bridge configuration delete."


def number(name):
    """`dot-bridge compute` is the first one, and `dot-bridge compute N` is number N."""
    match = re.fullmatch(re.escape(COMPUTE_CONFIG_NAME) + r"(?: ([0-9]+))?", name)
    return int(match[1] or 1)


def published(manager):
    """{name: id} of compute's configurations that this profile published for its account, in the order of use."""
    from .container_lock import compute_root

    record = _pending_record(manager.home / ".dot_bridge" / "cloud-readiness.json")
    receipts = record.get("publications")
    if not isinstance(receipts, dict) or record.get("account") != compute_root(manager.home, manager.asb).name:
        return {}
    names = {
        receipt["name"]: ident
        for ident, receipt in receipts.items()
        if isinstance(receipt, dict) and compute_config_name(receipt.get("name"))
    }
    return {name: names[name] for name in sorted(names, key=number)}


def free(manager, names, blocked, *, root=None):
    """The names without a lease, a reservation or a pause on this PC. An expired lease counts as free: the start ends
    it first."""
    from .compute_draft import grant_ended
    from .container_lock import ContainerLock, compute_root

    root = root or compute_root(manager.home, manager.asb)
    rows = manager.records(errors={})
    found = []
    for name, ident in names.items():
        slot = ContainerLock.compute(root, ident)
        owner = (slot.holder() or {}).get("worker")
        handle = (
            owner
            if owner in rows
            and rows[owner].get("environment_config_id") == ident
            and not rows[owner].get("reservation_released")
            else next(
                (
                    w
                    for w, r in rows.items()
                    if r.get("environment_config_id") == ident and not r.get("reservation_released")
                ),
                None,
            )
        )
        lease = rows.get(handle)
        if lease and not grant_ended(lease, 0):
            blocked[name] = f"held by {handle}" if owner == handle else f"lease record conflict with {handle}"
        elif not lease and owner:
            blocked[name] = "local reservation held"
        elif not lease and (left := slot.cooldown_left()):
            blocked[name] = f"local cooldown, {math.ceil(left)} s remaining"
        else:
            found.append(name)
    return found


def current_setup():
    return hashlib.sha256(build_spec().install_script.encode()).hexdigest()


def of_earlier_setup(receipt, now=None):
    """Whether a start on this published image is refused, because its setup is that of another version."""
    return receipt.get("recipe") not in (None, now or current_setup())


def candidates(manager, default, blocked):
    """The free configurations of this profile, or the default one, whose own refusal then says what is wrong. One
    with the setup of an earlier version is refused, so it comes only if no other one is free."""
    try:
        names = published(manager)
        found = free(manager, names, blocked)
        receipts = _pending_record(manager.home / ".dot_bridge" / "cloud-readiness.json")["publications"]
        now = current_setup() if found else None
        ready = [name for name in found if not of_earlier_setup(receipts[names[name]], now)]
        return ready or found or [default], len(names)
    except Exception:  # noqa: BLE001 - the start itself reports what is wrong with the profile or its account
        return [default], 0


def is_taken(exc):
    """Another lease or a pause of the bridge stands in the way of this configuration, and of no other one."""
    code = getattr(exc, "code", None)
    return code == "compute_slot_held" or (
        code == "cloud_env_busy"
        and (getattr(exc, "details", None) or {}).get("reason") in ("local_cooldown", "publication_running")
    )


def is_gone(exc):
    """The user deleted this configuration in the settings of the service. This profile still has its receipt."""
    details = getattr(exc, "details", None) or {}
    return getattr(exc, "code", None) == "cloud_env_config_error" and details.get("count") == 0


def none_free(exc, count):
    """The refusal of the last configuration, with what helps."""
    if is_gone(exc):
        exc.args = (f"{exc} Or let compute up --add-configuration make one.",)
        return exc
    if (getattr(exc, "details", None) or {}).get("reason") == "local_cooldown":
        return exc
    more = "No compute configuration of this profile is free. " if count > 1 else ""
    text = f"{more}{exc} Or let compute up --add-configuration add one."
    if isinstance(exc, ConfirmedRefusal):
        return ConfirmedRefusal(text, code=exc.code, details=exc.details)
    exc.args = (text,)
    return exc


def _listed(manager):
    return {cfg.get("name") for cfg in ConfigService(manager.asb).list()}


def places(manager):
    """{"free", "configurations"}: how many configurations a start could take now and how many this profile has. Leases
    come from the records of this PC. The service is asked once which configurations still exist, because a deleted one
    can have left its receipt here. If it does not answer, the receipts count. None if the records cannot be read."""
    try:
        names = published(manager)
        with suppress(Exception):
            there = _listed(manager)
            names = {name: ident for name, ident in names.items() if name in there}
        left = [name for name in free(manager, names, {}) if not _reserved(manager, name)]
    except Exception:  # noqa: BLE001 - only a forecast; the start itself reports what is wrong
        return None
    return {"free": len(left), "configurations": len(names)}


def forecast(manager, wanted, *, adding=False):
    """One line for the user before several leases start: how many fit, and what happens with the others."""
    seen = places(manager)
    if seen is None:
        return None
    free_now, missing = seen["free"], max(0, wanted - seen["free"])
    text = f"{wanted} machines are wanted, and {free_now} of {seen['configurations']} configurations are free."
    if not missing:
        return f"{text} All of them fit."
    if adding:
        side = f", up to {BUILDS_AT_ONCE} side by side" if missing > 1 else ""
        return f"{text} {missing} more will be made first{side}, {COMPUTE_IMAGE_MINUTES} minutes for each. {STAYS}"
    return (
        f"{text} So {free_now} of them fit, and {missing} will be refused. With --add-configuration the missing "
        f"configurations are made first, {COMPUTE_IMAGE_MINUTES} minutes for each."
    )


def new_names(manager, names):
    """The names for a new configuration, in the order of use. `names` are those of the service.

    An addition that was interrupted comes first, so that trying again never leaves a second one behind. One that
    `create` cannot finish, because it was begun with the setup or the guest inputs of another version or its approval
    failed, is passed over: it must not stand in the way of all later additions."""
    taken = {number(name) for name in names if compute_config_name(name)}
    here = published(manager)
    every = [COMPUTE_CONFIG_NAME, *(f"{COMPUTE_CONFIG_NAME} {index}" for index in range(2, MAX_NUMBER + 1))]
    left = [name for name in every if name not in here]
    files = {path.name for path in _snapshot_pending(manager.home, COMPUTE_CONFIG_NAME).parent.glob("*.pending")}
    begun = [name for name in left if _snapshot_pending(manager.home, name).name in files] if files else []
    present = {"fingerprint": build_spec().fingerprint, "guest_inbox": _desired_inbox()}
    for name in begun:
        try:
            record = _pending_record(_snapshot_pending(manager.home, name))
        except (BridgeError, OSError):
            taken.add(number(name))
            continue
        stopped = record.get("approval_failed") or record.get("approval_conflict")
        fits = "fingerprint" not in record or all(record.get(key) == value for key, value in present.items())
        if fits and not stopped:
            taken.add(number(name))
            yield name
        elif record.keys() - present.keys():
            taken.add(number(name))
        # Else it is only an intent of another version. Nothing was made, and the name is as free as any other.
    for name in left:
        if number(name) not in taken:
            yield name


def _start_lock(manager, name):
    from .container_lock import compute_root, workspace_root
    from .fileio import _ensure_private_dir

    root = workspace_root(compute_root(manager.home, getattr(manager, "asb", None)))
    _ensure_private_dir(root)
    return root / ("start-" + hashlib.sha256(name.encode()).hexdigest() + ".lock")


def _reserved(manager, name):
    return is_held(_start_lock(manager, name))


@contextmanager
def reservation(manager, name):
    # Not bound to a thread: one thread reserves several, and each build gives its own one back.
    guard = FileLock(str(_start_lock(manager, name)), thread_local=False)
    try:
        guard.acquire(timeout=0.1, poll_interval=0.02)  # A look of `places` takes a moment.
    except Timeout as exc:
        if (note := publisher(manager.home, name)) is not None and not note.get("for_start"):
            raise still_published(name, note) from exc
        raise ConfirmedRefusal(
            f"Configuration {name!r} is reserved for another start.", code="compute_slot_held"
        ) from exc
    try:
        yield guard
    finally:
        guard.release()


def _guest_inputs(name):
    from .compute_guest_bake import requested

    return requested(SimpleNamespace(configuration_action="create", config_name=name))


def claim(manager, count, reservations):
    """Choose `count` names for new configurations: [(name, reservation, whether nothing of it existed)].

    Each is reserved in `reservations`, and its intent is on disk, so that an interrupted addition is found and
    finished. Only this choice is made one after the other. The images are made side by side."""
    folder = manager.home / ".dot_bridge" / "env"
    make_directory(folder, parents=True, exist_ok=True)
    try:
        alone = take(folder / "compute-configuration.lock", ADD_WAIT_S, quiet_s=2)
    except Timeout as exc:  # Only of this lock. The image and the start have locks of their own.
        raise BridgeError("Another start still adds a configuration. Try again.", code="cloud_env_busy") from exc
    found = []
    with alone, _guest_inputs(COMPUTE_CONFIG_NAME):
        spec = build_spec()
        names = steady("Reading the configurations", lambda: _listed(manager))
        for name in new_names(manager, names):
            if is_held(_publication_lock_path(manager.home, name)):  # Somebody makes this one now.
                continue
            try:
                guard = reservations.enter_context(reservation(manager, name))
            except (ConfirmedRefusal, CloudEnvBusyError):
                continue
            pending = _snapshot_pending(manager.home, name)
            fresh = name not in names and not _pending_record(pending).get("config")
            if fresh:  # An intent without a configuration can be one of another version. This one replaces it.
                remove_pending(pending)
            if not pending.exists():
                _bind_pending(pending, replace(spec, name=name), None)
            found.append((name, guard, fresh))
            if len(found) == count:
                return found
    raise BridgeError("No number is left for another compute configuration.", code="invalid_input")


def build(manager, say, name, limit_s=BAKE_S, tries=None):
    """Create and publish the claimed configuration `name`. A refusal for lack of room at the service is repeated, and
    `tries` gets the seconds of the pause after each refused try."""
    for left in reversed(range(BUSY_TRIES)):
        try:
            with _guest_inputs(name):
                return cloudenv_command(manager.asb, manager.home, "create", config_name=name, timeout_s=limit_s)[0]
        except CloudEnvBusyError as exc:
            if not left or (exc.details or {}).get("reason") == "build_line":
                raise
            pause = min(max(exc.retry_after or 60, 30), 300)
            say(
                f"The service has no room for the build of {name!r} now ({exc}). Trying again in {pause:.0f} s "
                f"({BUSY_TRIES - left + 1} of {BUSY_TRIES})"
            )
        if tries is not None:
            tries.append(pause)
        _stage("waiting for room at the service")
        time.sleep(pause)


def _spent(stages, end):
    """{stage: seconds} of one build, summed over its tries. A part of less than a second is left out."""
    found = {}
    for (name, since), (_, until) in pairwise([*stages, (None, end)]):
        found[name] = found.get(name, 0) + until - since
    return {name: round(seconds, 1) for name, seconds in found.items() if seconds >= 1}


def add(manager, say, *, none=False, reservations=None):
    """Create and publish one configuration. Returns its name."""
    with ExitStack() if reservations is None else nullcontext(reservations) as held:
        ((name, _, _),) = claim(manager, 1, held)
        why = "This profile has no compute configuration yet." if none else "No compute configuration is free."
        say(f"{why} Adding {name!r} and preparing its image, for at most {BAKE_S // 60} minutes. {STAYS}")
        phase("making the image", COMPUTE_IMAGE_MINUTES)
        mine = for_start.set(True)
        try:
            build(manager, say, name)
        except Exception as exc:
            exc.compute_config, exc.build_failed = name, True
            raise
        finally:
            for_start.reset(mine)
    say(f"The configuration {name!r} is ready.")
    return name


def create_many(manager, count, say, *, at_once=BUILDS_AT_ONCE, limit_s=BAKE_S):
    """Make `count` compute configurations side by side: (report, exit code). Each has its own image and its own
    proofs, exactly as if it was made alone. One that fails stops no other one, but two in a row start no more."""
    if type(count) is not int or type(at_once) is not int or count < 1 or at_once < 1:
        raise ValidationError("Give a count of configurations of 1 or more.")
    began, rows, failures = time.monotonic(), {}, 0
    guard, stop, running = threading.Lock(), threading.Event(), {}

    def ready():
        return sum(row["state"] == "ready" for row in list(rows.values()))

    def standing():
        """All of them in one line, with the part of a build that has lasted longest."""
        text, now = f"making {count} configurations, {ready()} ready", time.monotonic()
        parts = [(stages[-1][1], name, stages[-1][0]) for name, stages in list(running.items()) if stages]
        if parts:
            since, name, what = min(parts)
            text += f"; longest wait: {name!r}, {what} for {max(1, round((now - since) / 60))} min"
        return text

    def one(name, held, fresh):
        nonlocal failures
        waiting.set(None)  # One line each minute speaks for all of them.
        started, stages, tries = time.monotonic(), [], []
        build_stages.set(stages)
        row = {"name": name, "state": "not_started"}
        try:
            if stop.is_set():
                if fresh:
                    remove_pending(_snapshot_pending(manager.home, name))
                return
            running[name] = stages
            out = build(manager, say, name, limit_s, tries)
            row = {"name": name, "state": "ready"}
            row.update({key: out[key] for key in ("status", "next_call") if out.get("cleanup") and out.get(key)})
        except Exception as exc:  # noqa: BLE001 - one that fails must not hide the others
            from .compute_admission import build_recovery

            row = {"name": name, "state": "failed", "reason": getattr(exc, "code", type(exc).__name__)}
            row.update(detail=said(exc)[:600], next_argv=build_recovery(manager, name))
        finally:
            held.release()
            running.pop(name, None)
            with guard:
                ended = time.monotonic()
                if row["state"] != "not_started":
                    row.update(seconds=round(ended - started, 1), tries=len(tries) + 1)
                    if tries:
                        row["waited_seconds"] = round(sum(tries), 1)
                    row["stages"] = _spent(stages, ended)
                rows[name] = row
                failures = failures + 1 if row["state"] == "failed" else 0 if row["state"] == "ready" else failures
                if failures >= 2:
                    stop.set()
                if row["state"] == "ready":
                    again = f", {len(tries) + 1} tries" if tries else ""
                    say(f"{ready()} of {count} ready: {name!r} after {(ended - started) / 60:.1f} min{again}")
                elif row["state"] == "failed":
                    say(f"{name!r} failed: {row['detail']}")

    with ExitStack() as reservations:
        claimed = claim(manager, count, reservations)
        side = min(at_once, count)
        say(
            f"Making {count} compute configurations, {side} at a time, {COMPUTE_IMAGE_MINUTES} minutes for each: "
            f"{', '.join(repr(name) for name, _, _ in claimed)}. {STAYS}"
        )
        phase(standing)
        interrupted = False
        with ThreadPoolExecutor(side, thread_name_prefix="configuration") as pool:
            jobs = [pool.submit(copy_context().run, one, *item) for item in claimed]
            while True:
                try:
                    if not wait(jobs, timeout=0.5).not_done:
                        break
                except KeyboardInterrupt:
                    interrupted = True
                    stop.set()
                    say("Stopping. No other build begins. Those that run now are finished first.")
        phase(None)
    report = {
        "status": "ready" if ready() == count else "partial" if ready() else "failed",
        "asked": count,
        "ready": ready(),
        "seconds": round(time.monotonic() - began, 1),
        "configurations": [rows[name] for name, _, _ in claimed],
        "next_call": None,
    }
    if missing := count - report["ready"]:
        from .install_mcp import launcher_command
        from .owned_compute import _display_command

        argv = [launcher_command(), "--codex-home", str(manager.home.resolve()), "configuration", "create"]
        report["next_call"] = _display_command([*argv, "--count", str(missing)])["action"]
    return report, 130 if interrupted else int(bool(missing))


def tell_unconfirmed(manager, say):
    """An earlier start whose outcome nobody knows holds its configuration. This start takes another one: say so.
    Without the handle, because the start can belong to another session."""
    from .compute_draft import reply_lost
    from .env_access import DRAFT_SETTLE_S

    try:
        rows = manager.records(errors={})
    except Exception:  # noqa: BLE001 - the start itself reports an unreadable map
        return
    for row in rows.values():
        if reply_lost(row):
            due = clock_text(row.get("create_at", row.get("created", 0)) + DRAFT_SETTLE_S)
            say(
                "The service did not confirm an earlier start, which still holds its configuration. From "
                f"{due} on, the lease timer or dot_bridge compute reap settles it."
            )


def still_published(name, note):
    """The refusal while another command makes the image of `name`."""
    spent = time.time() - note["since"] if note else 0
    return CloudEnvBusyError(
        f"{publishing_text(name, note)} Repeat compute up then.",
        retry_after=math.ceil(max(60, COMPUTE_IMAGE_S - spent)),
        details={"reason": "publication_running"},
    )


def explained(manager, name, exc):
    """A configuration without a finished image refuses a start. Say whether its image is being made now, or whether
    the command that made it ended too early. Any other refusal stays as it is."""
    if not getattr(exc, "before_dispatch", False) or getattr(exc, "code", None) not in (
        "environment_unverified",
        "cloud_env_config_error",
    ):
        return exc
    try:
        if (note := publisher(manager.home, name)) is not None:
            return still_published(name, note)
        if not _pending_record(_snapshot_pending(manager.home, name)):
            return exc
    except (BridgeError, OSError):  # An unreadable journal has its own message.
        return exc
    exc.args = (
        f"The image of {name!r} is not finished: the command that published it ended too early, and none publishes it "
        "now. Run the next command to finish it, then repeat compute up.",
    )
    return exc


def being_published(manager, default):
    """(name, note) of the compute configuration whose image is ready first, or None. One that another `compute up`
    makes for its own machine does not count."""
    found = {}
    if (note := publisher(manager.home, default)) is not None:
        found[default] = note
    for path in (manager.home / ".dot_bridge").glob("cloud-snapshot.*.work"):
        note = holder(path.with_suffix(".lock"))
        if note and compute_config_name(note.get("name")):
            found[note["name"]] = note
    found = [(name, note) for name, note in found.items() if not note.get("for_start")]
    return min(found, key=lambda item: item[1].get("since", math.inf), default=None)


def await_image(manager, name):
    """Wait until no command publishes `name`, with a line each minute. False: it took too long."""
    try:
        with take(_publication_lock_path(manager.home, name), BAKE_S, typical_s=COMPUTE_IMAGE_S):
            pass
    except Timeout:
        return False
    for _ in range(25):  # `configuration create --count` gives its reservation back a moment after the lock.
        if not _reserved(manager, name):
            break
        time.sleep(0.2)
    return True


def allocate(manager, start, *, name, named, adding, say, patient=False):
    """Start a lease on `name`, or without a named configuration on the first free one: (configuration, allocation).

    `start(name)` is one attempt. It refuses a configuration that another start took in the meantime. `patient`: if
    none is free, wait for one whose image another command makes now."""

    blocked = {}

    def attempt(names):
        refused = None
        for candidate in names:
            try:
                with reservation(manager, candidate):
                    return (candidate, start(candidate)), None
            except BridgeError as failure:
                exc = explained(manager, candidate, failure)
                exc.compute_config = candidate
                if named or not (is_taken(exc) or is_gone(exc)):
                    raise exc from (failure if exc is not failure else failure.__cause__)
                blocked.setdefault(candidate, str(exc))
                if refused is None or is_taken(exc) or is_gone(refused):
                    refused = exc
        return None, refused

    names, count = ([name], 1) if named else candidates(manager, name, blocked)
    if not named:
        tell_unconfirmed(manager, say)
    done, refused = attempt(names)
    if done:
        return done
    if not adding and (making := being_published(manager, name)):
        ready, note = making
        if patient and await_image(manager, ready):
            names, count = candidates(manager, name, blocked := {})
            done, refused = attempt(names)
            if done:
                return done
        else:
            refused = still_published(ready, note)
            refused.compute_config = ready
            blocked.setdefault(ready, str(refused))
    if not adding:
        error = none_free(refused, max(count, len(names)))
        error.configurations = blocked
        raise error
    # A lease can have ended since the first look, and one place more or less is 6 to 10 minutes.
    names, count = candidates(manager, name, blocked)
    done, refused = attempt(names)
    if done:
        return done
    with ExitStack() as reservations:  # Up to the end of the start, so that nobody else takes the new one.
        # One with a lease is no candidate, so a missing candidate alone does not say that there is none.
        added = add(manager, say, none=is_gone(refused) and len(names) >= count, reservations=reservations)
        try:
            return added, {**start(added), "configuration_added": True}
        except Exception as exc:
            exc.compute_config, exc.configuration_added = added, True
            raise
