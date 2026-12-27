# SPDX-License-Identifier: 0BSD
"""Which of compute's configurations `compute up` uses, and how it adds one.

Every configuration holds one lease. Without --compute-configuration a start takes the first configuration of this
profile that has
none. Only --add-configuration makes another one, because it stays until somebody deletes it."""

import hashlib
import math
import re
from contextlib import ExitStack, contextmanager
from dataclasses import replace

from filelock import FileLock, Timeout

from .cloud_worker_env import (
    COMPUTE_CONFIG_NAME,
    COMPUTE_IMAGE_MINUTES,
    ConfigService,
    _bind_pending,
    _pending_record,
    _snapshot_pending,
    build_spec,
    cloudenv_command,
    compute_config_name,
)
from .compute_errors import ConfirmedRefusal
from .compute_record import clock_text
from .compute_repeat import phase, steady, take
from .errors import BridgeError

ADD_WAIT_S = 2700
BAKE_S = 1800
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


def candidates(manager, default, blocked):
    """The free configurations of this profile, or the default one, whose own refusal then says what is wrong."""
    try:
        names = published(manager)
        return free(manager, names, blocked) or [default], len(names)
    except Exception:  # noqa: BLE001 - the start itself reports what is wrong with the profile or its account
        return [default], 0


def is_taken(exc):
    """Another lease or a pause of the bridge stands in the way of this configuration, and of no other one."""
    code = getattr(exc, "code", None)
    return code == "compute_slot_held" or (
        code == "cloud_env_busy" and (getattr(exc, "details", None) or {}).get("reason") == "local_cooldown"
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


def next_name(manager, names):
    """An addition that was interrupted is finished first, so that trying again never leaves a second one behind."""
    taken = {number(name) for name in names if compute_config_name(name)}
    here = published(manager)
    every = [COMPUTE_CONFIG_NAME, *(f"{COMPUTE_CONFIG_NAME} {index}" for index in range(2, MAX_NUMBER + 1))]
    left = [name for name in every if name not in here]
    begun = {path.name for path in _snapshot_pending(manager.home, COMPUTE_CONFIG_NAME).parent.glob("*.pending")}
    for name in left if begun else ():  # Before every free name, because that one can have the lower number.
        if _snapshot_pending(manager.home, name).name in begun:
            return name
    for name in left:
        if number(name) not in taken:
            return name
    raise BridgeError("No number is left for another compute configuration.", code="invalid_input")


@contextmanager
def reservation(manager, name):
    from .container_lock import compute_root, workspace_root

    from .fileio import _ensure_private_dir

    root = workspace_root(compute_root(manager.home, getattr(manager, "asb", None)))
    _ensure_private_dir(root)
    guard = FileLock(str(root / ("start-" + hashlib.sha256(name.encode()).hexdigest() + ".lock")))
    try:
        guard.acquire(timeout=0)
    except Timeout as exc:
        raise ConfirmedRefusal(
            f"Configuration {name!r} is reserved for another start.", code="compute_slot_held"
        ) from exc
    try:
        yield
    finally:
        guard.release()


def add(manager, say, *, none=False, reservations=None):
    """Create and publish one configuration. Returns its name."""
    from types import SimpleNamespace

    from .compute_guest_bake import requested

    service = ConfigService(manager.asb)
    name = next_name(manager, {c.get("name") for c in steady("Reading the configurations", service.list)})
    if reservations is not None:
        reservations.enter_context(reservation(manager, name))
    why = "This profile has no compute configuration yet." if none else "No compute configuration is free."
    say(f"{why} Adding {name!r} and preparing its image, for at most {BAKE_S // 60} minutes. {STAYS}")
    phase("making the image", COMPUTE_IMAGE_MINUTES)
    try:
        with requested(SimpleNamespace(configuration_action="create", config_name=name)):
            pending = _snapshot_pending(manager.home, name)
            if not pending.exists():
                # Written before the request, so that an interrupted addition is found and finished.
                _bind_pending(pending, replace(build_spec(), name=name), None)
            cloudenv_command(manager.asb, manager.home, "create", config_name=name, timeout_s=BAKE_S)
    except Exception as exc:
        exc.compute_config, exc.build_failed = name, True
        raise
    say(f"The configuration {name!r} is ready.")
    return name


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


def allocate(manager, start, *, name, named, adding, say):
    """Start a lease on `name`, or without a named configuration on the first free one: (configuration, allocation).

    `start(name)` is one attempt. It refuses a configuration that another start took in the meantime."""

    blocked = {}

    def attempt(names):
        refused = None
        for candidate in names:
            try:
                with reservation(manager, candidate):
                    return (candidate, start(candidate)), None
            except BridgeError as exc:
                exc.compute_config = candidate
                if named or not (is_taken(exc) or is_gone(exc)):
                    raise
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
    if not adding:
        error = none_free(refused, max(count, len(names)))
        error.configurations = blocked
        raise error
    (manager.home / ".dot_bridge" / "env").mkdir(parents=True, exist_ok=True)
    try:
        alone = take(manager.home / ".dot_bridge" / "env" / "compute-configuration.lock", ADD_WAIT_S)
    except Timeout as exc:  # Only of this lock. The image and the start have locks of their own.
        raise BridgeError("Another start still adds a configuration. Try again.", code="cloud_env_busy") from exc
    with alone, ExitStack() as reservations:
        # Another start can have added one, or a lease can have ended, while this one waited.
        names, count = candidates(manager, name, blocked)
        done, refused = attempt(names)
        if done:
            return done
        # One with a lease is no candidate, so a missing candidate alone does not say that there is none.
        added = add(manager, say, none=is_gone(refused) and len(names) >= count, reservations=reservations)
        try:
            return added, {**start(added), "configuration_added": True}
        except Exception as exc:
            exc.compute_config, exc.configuration_added = added, True
            raise
