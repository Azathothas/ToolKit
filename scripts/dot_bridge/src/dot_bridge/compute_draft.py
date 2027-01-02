"""Creation and retirement authority for a compute-owned threadless onboarding draft."""

import hashlib
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

from .cloud_env import PHASE_STOPPED
from .compute_errors import ABSENT_RPC, ConfirmedRefusal
from .compute_record import LeaseRow, clock_text, reconcile, soon_text, step
from .errors import AsbRpcError, BridgeError, ObservationConflict
from .runtime_env import server_clock_offset

# The record format of this build. Leases of the builds before it use other locks for the same record, so the two
# builds must not manage one lease together.
SCHEMA = 2
REPLACEMENT_SOURCE = "compute-replace-source/2"
SOURCE_SCHEMAS = (REPLACEMENT_SOURCE, "compute-replace-source/1")
REPLACEMENT_DESTINATION = "compute-replace-destination/2"
DESTINATION_SCHEMAS = (REPLACEMENT_DESTINATION, "compute-replace-destination/1")
REPLACEMENT_RETIREMENT = "compute-replace-retirement/2"
RETIREMENT_SCHEMAS = (REPLACEMENT_RETIREMENT, "compute-replace-retirement/1")
OTHER_BUILD = "lease_from_other_build"


def operation(manager, worker, wait=30.0, action="lease work"):
    """The work lock of a lease: one repair, certification, checkpoint or retirement at a time (compute_record)."""
    lock = manager._operation(worker)
    lock.timeout = wait
    lock.action = action
    return lock


def state(manager, worker, wait=30.0):
    """The short lock around one decision on the stored record. Never held across a service call or a login."""
    return side_lock(manager, worker, "state", wait)


def side_lock(manager, worker, kind, wait=30.0):
    lock = manager._lease_lock(worker, kind)
    lock.timeout = wait
    return lock


def other_build(row):
    receipt = row.get("compute")
    if isinstance(receipt, dict) and receipt.get("schema") in SOURCE_SCHEMAS:
        return not (receipt.get("replacement_access") and receipt.get("replacement_retire"))
    if isinstance(receipt, dict) and receipt.get("schema") in DESTINATION_SCHEMAS:
        return not (receipt.get("replacement_id") and receipt["replacement_id"] == receipt.get("replacement_receipt"))
    if isinstance(receipt, dict) and receipt.get("schema") in RETIREMENT_SCHEMAS:
        source = (receipt.get("saved_source") or {}).get("replacement") or {}
        ident = receipt.get("replacement_retire")
        if source.get("retained") is True:
            previous = receipt.get("replacement_old") or {}
            ident = previous.get("id") if previous.get("new") == source.get("winner") else None
        return not (
            row.get("state") == "cleanup_pending"
            and source.get("id")
            and source["id"] == ident
            and source.get("handle") == receipt.get("generation")
        )
    return isinstance(receipt, dict) and receipt.get("schema") != SCHEMA


def require(condition, reason, why=None):
    """`why` names the reason for a program, for example one that passes by itself (compute_errors.PASSING)."""
    if not condition:
        raise BridgeError(reason, code="environment_unverified", details={"reason": why} if why else None)


def field(data, name, default=None):
    require(isinstance(data, dict), "Malformed draft receipt.", "unreadable_answer")
    first, *parts = name.split("_")
    camel = first + "".join(word.title() for word in parts)
    value = data.get(name, data.get(camel, default))
    require(camel not in data or data[camel] == value, "Conflicting draft receipt aliases.", "unreadable_answer")
    return value


def identity(value):
    return isinstance(value, str) and bool(value) and value.strip() == value


def context(manager):
    require(manager.asb.auth.codex_home.resolve() == manager.home.resolve(), "Compute profile changed.")
    credentials = manager.asb.auth.read(refresh_if_expired=False)
    principal = credentials.claims.chatgpt_user_id
    require(identity(principal) and identity(credentials.account_id), "Unverified compute principal.")
    require(credentials.claims.chatgpt_account_id in (None, credentials.account_id), "Conflicting compute account.")
    return {
        "profile": str(manager.home.resolve()),
        "principal": hashlib.sha256(principal.encode()).hexdigest(),
        "account": hashlib.sha256(credentials.account_id.encode()).hexdigest(),
    }


def verify_publication(manager, config_id, cfg, published, spec):
    """An allocated lease retains its operator receipt across diagnostic history refreshes."""
    from .cloud_worker_env import publication_journal, verify

    require(
        isinstance(published, dict)
        and isinstance(spec.install_script, str)
        and isinstance(field(cfg, "install_script"), str)
        and cfg.get("id") == published.get("config") == config_id
        and identity(cfg.get("name"))
        and cfg["name"] == published.get("name")
        and field(cfg, "version_id") == published.get("version")
        and type(published.get("revision")) is int
        and str(field(cfg, "version_revision")) == str(published["revision"])
        and re.fullmatch("[0-9a-f]{64}", str(published.get("manifest", "")))
        and published.get("recipe") == hashlib.sha256(spec.install_script.encode()).hexdigest()
        and hashlib.sha256((field(cfg, "install_script") or "").encode()).hexdigest() == published["recipe"]
        and verify(cfg, spec)["ok"],
        "Stale or foreign compute publication: this profile has no current receipt of this image, or its setup is that "
        "of another version. This makes the image again: dot_bridge configuration update --compute-configuration "
        f'"{(cfg or {}).get("name")}"',
    )
    _, _, unfinished = publication_journal(manager.home, published["name"], config_id)
    require(not unfinished, "Compute publication is unfinished.")
    return published


# Only already allocated leases can use these reviewed recipe/relay pairs.
# 9cdc862 was the last publication before guest assets were added.
DUAL_PLANE_RECIPE = "435ef46e460bca190cd67a57532172450b74f3496b260fa71dfa005e68f7cd63"  # PinnedSha256
GUEST_DEFAULTS_RECIPE = "b411075cc9f26f5f8e30cfef06171bd8c30bfc318256968bf1ae38ee270dda9b"  # PinnedSha256
GUEST_KIT_RECIPE = "0e863d2e6c9bee1350848fdc827c306566ae7447a6a019814c91295c57aeee16"  # PinnedSha256
PREVIOUS_GUEST_RECIPE = "4e527ee30173d3684e0ba66c27b5846f7e0013b467501a089ba68e5eafa575f0"  # PinnedSha256
PRIOR_LEASE_RECIPES = {
    PREVIOUS_GUEST_RECIPE: (None, True),  # None: the relay pin of BOUND_RECIPES.
    GUEST_KIT_RECIPE: (None, True),
    GUEST_DEFAULTS_RECIPE: ("8294bf522806f1d91618bf6802ac6f8c29b50b14ca13192ab8d068ca800e3c19", True),  # PinnedSha256
    DUAL_PLANE_RECIPE: ("8294bf522806f1d91618bf6802ac6f8c29b50b14ca13192ab8d068ca800e3c19", True),  # PinnedSha256
    # (relay pin, include guest assets in the manifest inventory)
    "c2675f21eb0b158666ef42e9158e0c62e3fc44a82bbc8b02cab72e28f61770d7": (  # PinnedSha256
        "e14256189186b3350cd1f1130d78e510c4524ecd34d572053d3dbd857cfdc474",  # PinnedSha256
        False,
    ),
    "ff1cd0c7f32580e310d667102179bf835f605f4f9840eab6ba4512a22e424af5": (  # PinnedSha256
        "f974ace6ff8e79a70220975dc0189c46117b2536cbdf0c3562c0e36d85092761",  # PinnedSha256
        True,
    ),
}


def prior_recipe(member):
    recipe = PRIOR_LEASE_RECIPES.get(bound := (member.get("publication") or {}).get("recipe"))
    if recipe and recipe[0] is None:
        from .cloud_worker_env import BOUND_RECIPES

        recipe = BOUND_RECIPES[bound][1], recipe[1]
    if recipe and ("guest_options" not in member or recipe[1]):
        return recipe
    return None


def legacy_guest_relay(member):
    return bool(prior_recipe(member)) and member["publication"]["recipe"] not in (
        DUAL_PLANE_RECIPE,
        PREVIOUS_GUEST_RECIPE,
        GUEST_DEFAULTS_RECIPE,
        GUEST_KIT_RECIPE,
    )


def lease_manifest(manager, row):
    from .cloud_worker_env import guest_manifest

    return guest_manifest(
        manager.service,
        row["environment_id"],
        expected=row["compute"]["publication"]["manifest"],
        **manifest_options(row["compute"]),
    )


def manifest_options(member):
    """The relay pin of the lease's own bake, and whether its guest inputs are attested too."""
    from .cloud_worker_env import BOUND_RECIPES

    prior, bound = prior_recipe(member), BOUND_RECIPES.get(member["publication"].get("recipe"))
    return {"guest": "guest_options" in member, "relay_digest": prior[0] if prior else bound[1] if bound else None}


def publication(manager, config_id, cfg):
    from .cloud_worker_env import build_spec, published_manifest

    spec = build_spec()
    approved = published_manifest(manager.asb, manager.home, cfg, spec)
    return verify_publication(manager, config_id, cfg, approved, spec)


class LeaseRowChanged(ObservationConflict):
    """An overlapping local store invalidated the caller's snapshot."""


def compute_receipt(row):
    receipt = row.get("compute")
    require(
        isinstance(receipt, dict),
        "This environment has no compute receipt. Run dot_bridge compute list to see its management command.",
    )
    return receipt


def check_row(manager, worker, row):
    receipt = compute_receipt(row)
    if other_build(row):
        raise ConfirmedRefusal(
            "Another build of dot_bridge created this lease, so this build leaves it alone. "
            "Check, extend or retire it with the build that created it.",
            code=OTHER_BUILD,
        )
    require(
        receipt.get("context") == context(manager)
        and receipt["context"]["account"] == row.get("account")
        and receipt.get("class") == "dot_draft"
        and row.get("mode") == "draft"
        and not any(row.get(key) for key in ("snapshot", "approval", "thread_id", "onboarding_thread", "owner"))
        and worker == receipt.get("generation"),
        "Compute lease principal, generation or reservation changed.",
    )
    stored = manager.record(worker)
    if stored != row and not (isinstance(row, LeaseRow) and stored is not None and reconcile(row, stored)):
        raise LeaseRowChanged("Compute lease changed during observation.", code="environment_unverified")
    return receipt


def local(manager, worker, row, *, retiring=False, slot=None):
    receipt = check_row(manager, worker, row)
    if slot is None:
        slot = manager._reservation(row)
    held = slot.holder() or {}
    pre_create = row.get("create_intent") is False and "request" not in receipt
    held_here = held.get("session") == worker == held.get("worker") and (
        held == receipt.get("reservation") or (pre_create and "reservation" not in receipt)
    )
    released_here = (
        retiring
        and row.get("release_pending") is True
        and row.get("last_phase") == "deleted"
        and slot.released(worker, worker)
    )

    require(held_here or released_here, "Compute reservation changed.")
    return receipt


class DispatchAuthorityChanged(BridgeError):
    """The caller may no longer dispatch or settle the row it started with."""


def check_dispatch(manager, worker, row):
    try:
        local(manager, worker, row)
    except BridgeError as exc:
        raise DispatchAuthorityChanged(str(exc), code="environment_unverified") from exc


def undispatched(row):
    receipt = row.get("compute")
    return (
        isinstance(receipt, dict)
        and row.get("create_intent") is False
        and not any(row.get(k) for k in ("draft_id", "environment_id", "thread_id", "approval"))
        and "response" not in receipt
        and ("request" not in receipt or receipt.get("rejected") is True)
    )


def create_unconfirmed(row):
    """The reply to the request for this container was lost, or its start was killed. It may exist or not."""
    receipt = row.get("compute")
    return bool(
        isinstance(receipt, dict)
        and row.get("create_intent")
        and "request" in receipt
        and "response" not in receipt
        and receipt.get("rejected") is not True
        and not any(row.get(key) for key in ("draft_id", "environment_id", "thread_id"))
    )


def reply_lost(row):
    """The same for people. While `compute up` still waits for the reply, its record looks alike."""
    from .env_access import DRAFT_SETTLE_S

    waiting = row.get("state") == "starting" and "create_ended_at" not in row
    age = time.time() - row.get("create_at", row.get("created", 0))
    return create_unconfirmed(row) and not (waiting and age < DRAFT_SETTLE_S)


def unseen_until(row):
    """A request that got no answer can have made a machine, and no read finds it: the service names no draft for a
    configuration whose machine runs (measured 2026-12-26). No record extends such a machine, so it ends with its first
    grant. The request does not say how long that one is. This is the longest."""
    from .env_access import DRAFT_SETTLE_S
    from .found_container import GRANT_S

    return row.get("create_at", row.get("created", 0)) + DRAFT_SETTLE_S + GRANT_S


def unseen_text(until):
    """`until` is None for a record without a usable time."""
    ends = "" if until is None else f" It ends by itself at {soon_text(until)} at the latest."
    return "The start got no answer. A machine may exist that nobody can find." + ends


def unconfirmed_text(row, worker):
    from .env_access import DRAFT_SETTLE_S
    from .found_container import text

    if found := text(row):
        return "The service did not confirm the new container. " + found
    free = row.get("create_at", row.get("created", 0)) + DRAFT_SETTLE_S
    who = f"he lease timer or dot_bridge compute reap {worker} frees its name and its configuration."
    return f"{unseen_text(unseen_until(row))} " + (
        f"From {soon_text(free)} on, t{who}" if free > time.time() else f"T{who}"
    )


def settle_lost_create(manager, worker, row):
    """The rule for every draft with a lost reply (Environments._reconcile_draft). Some minutes after the request the
    configuration shows no draft, or the marked one of another lease: then this start is given up, and the user hears
    that a machine may run unseen (unseen_until). A draft from the time of this request that nobody has marked or used
    is taken over only to end it. Anything else stays open."""
    if not create_unconfirmed(row):
        return
    check_row(manager, worker, row)
    if manager._reconcile_draft(worker, row):
        row["create_intent"] = False
        row["compute"]["rejected"] = True
        if not row.get("create_look"):
            row["compute"]["unseen_until"] = unseen_until(row)
        manager._store(worker, row)
    elif create_unconfirmed(row):
        raise BridgeError(
            unconfirmed_text(row, worker), code="cleanup_pending", details={"reason": "create_unconfirmed"}
        )


def identities(row):
    receipt = row["compute"]
    config_id = row["environment_config_id"]
    require(
        receipt.get("request") == {"environment_config_id": config_id, "start_thread": False}
        and receipt["request"]["start_thread"] is False,
        "Invalid compute create request.",
    )
    reply = receipt.get("response")
    draft, env = field(reply, "draft_id"), field(reply, "environment_id")
    require(
        identity(draft)
        and identity(env)
        and field(reply, "thread_id", "") == ""
        and field(reply, "environment_config_id", config_id) == config_id,
        "Incomplete or threaded compute create response.",
    )
    return draft, env


def check_binding(obj, config, env, draft):
    for key, value in (
        ("environment_config_id", config),
        ("environment_id", env),
        ("thread_id", ""),
        ("draft_id", draft),
    ):
        require(field(obj, key, value) == value, "Conflicting draft identity.")


def service_time(now=None):
    """The time by the clock of the service, which alone ends a grant. The clock of this PC can be hours wrong."""
    return (time.time() if now is None else now) + server_clock_offset()


_undated_notice_lock = threading.Lock()
_undated_notice_logged = False


def undated_service_time():
    """An undated reply permits a local estimate for renewal and stop patience."""
    global _undated_notice_logged
    with _undated_notice_lock:
        if not _undated_notice_logged:
            logging.getLogger(__name__).info(
                "The service replied without a usable Date. Using the PC clock for this estimate."
            )
            _undated_notice_logged = True
    return service_time()


def grant_ended(row, slack=60):
    """The end that the service granted has passed, with room for a small clock difference."""
    grant = (row.get("compute") or {}).get("grant")
    return isinstance(grant, (int, float)) and service_time() > grant + slack


# The platform can stop a machine for minutes and start it again with all its files. A user who ends the lease waits for
# that so long, for the copy of the outputs.
STOPPED_PATIENCE_S = 900
CONTAINER_STOPPED = "container_stopped"
CONFIGURATION_DELETED = "configuration_deleted"


def own_end(grant=None):
    return f"at {clock_text(grant)}" if isinstance(grant, (int, float)) else "at most 6 hours after its last renewal"


def deleted_text(grant=None):
    return (
        "Its configuration was deleted, and without it the service does not end the machine. The machine ends with "
        f"its grant, {own_end(grant)}. The bridge settles the lease then."
    )


def unproven_text(grant=None):
    return (
        "The service calls the machine stopped and has no draft of it any more, so there was nothing to end. If the "
        f"platform starts it again, it ends by itself with its grant, {own_end(grant)}."
    )


def has_ended(manager, worker, row, phase, *, patience=False):
    """The machine will not come back: deleted, or stopped and its grant is over. Until then the platform can start it
    again with its files, so the timer and a sweep keep its lease. `patience`: its user ends the lease, and then a stop
    of STOPPED_PATIENCE_S is enough."""
    member = row["compute"]
    if phase == "deleted":
        return True
    if phase not in PHASE_STOPPED:
        if member.pop("stopped_since", None) is not None:
            member.pop("service_stopped_since", None)
            manager._store(worker, row)
        return False
    # A start that ended right after its machine was made has read no grant yet. Then only the service knows it.
    if (member.get("grant") is None or grant_ended(row, 0)) and grant_over(manager, row):
        return True
    from .runtime_env import recent_service_time

    current = recent_service_time(300)
    dated = current is not None
    if not dated:
        current = undated_service_time()
    since = member.get("stopped_since")
    # Start a fresh patience period when switching between service and local time.
    if since is None or dated != (member.get("service_stopped_since") == since) or since > current:
        since = member["stopped_since"] = current
        if dated:
            member["service_stopped_since"] = since
        else:
            member.pop("service_stopped_since", None)
        manager._store(worker, row)
    return patience and current - since >= STOPPED_PATIENCE_S


def retire_ended(manager, worker, row):
    """The service confirmed the end. Publish once when retirement is committed."""
    from .compute_session import alias_of
    from .events import publish

    member = row["compute"]
    if member.get("replacement_access") and member.get("replacement_retire"):
        # The service confirmed the end. The relay process cannot survive it.
        # Ordinary release erases the local pair along with this handle's keys.
        member.pop("replacement_access")
        if "replacement_door" in member:
            member["replacement_door"].update(withdrawn=True, ended=True)
        if member.get("schema") in SOURCE_SCHEMAS:
            member["schema"] = SCHEMA
    member["service_ended"] = True
    row["state"] = "cleanup_pending"
    manager._store(worker, row)
    publish(manager.home, "lease.ended", alias_of(row["compute"]) or worker)


def confirmed_expiry(row, grant, now=None):
    """A wall-clock change must not authorize discarding a retained disk."""
    from .runtime_env import recent_service_time

    observed = recent_service_time(300)
    return observed is not None and observed >= grant


def grant_over(manager, row):
    """For a machine whose stored end has passed. That end can be old, because another PC can have extended the lease.
    Only the service ends it: it names an end that has passed, or it says that it knows no such machine. No answer, a
    refusal and an answer that nobody can read are no end. A fault of this program is raised, so that it is seen."""
    import httpx

    from .compute_lifecycle import grant_deadline

    try:
        grant = grant_deadline(manager, row)  # Its answer also sets the clock that is used next.
    except AsbRpcError as exc:
        return absent(exc)
    except (*FAILURES, httpx.HTTPError):
        return False
    return confirmed_expiry(row, grant)


def environment_status(manager, row, env, *, running):
    """The service's status of this lease's environment. After the end of its grant the service may forget it: then it
    says so. An answer without a phase says nothing, so the service is asked for the end of the grant, too."""
    try:
        status = manager.service.status(env)
    except AsbRpcError as exc:
        if (
            running
            or not grant_ended(row)
            or not absent(exc)
            or not confirmed_expiry(row, row["compute"]["grant"] + 60)
        ):
            raise
        return {"phase": "deleted", "inferred": "grant_ended"}
    if not running and not identity(status.get("phase")) and grant_ended(row) and grant_over(manager, row):
        return {**status, "phase": "deleted", "inferred": "grant_ended"}
    return status


def absent(exc):
    """The typed answer that the service has no such object. A lost connection is no such answer."""
    return str(exc.rpc_code).upper() in ABSENT_RPC and exc.status_code in (None, 200, 404) and not exc.__cause__


def surviving_configuration(service, config):
    """The configuration, or None if somebody deleted it."""
    try:
        return service.read(config)
    except AsbRpcError as exc:
        if not absent(exc):
            raise
        return None


def start_publication(receipt, config):
    """The publication that this lease was started from, as its record holds it. The start compared it with the
    configuration at the service (publication)."""
    from .cloud_worker_env import BOUND_RECIPES, build_spec

    started = receipt.get("publication")
    require(
        isinstance(started, dict)
        and started.get("config") == config
        and identity(started.get("version"))
        and re.fullmatch("[0-9a-f]{64}", str(started.get("manifest", ""))),
        "Invalid compute publication.",
    )
    known = started.get("recipe") in BOUND_RECIPES or prior_recipe(receipt)
    require(
        known or started.get("recipe") == hashlib.sha256(build_spec().install_script.encode()).hexdigest(),
        "This build does not know the setup of this lease.",
    )
    return started


def proof(manager, worker, row, *, running=False, ending=None, renewing=False):
    """Prove that the machine of this lease is ours. Returns the draft revision, or None, and the machine's status.

    The machine is what the start made: its own draft names the published version that it was made from. What the
    configuration holds today says nothing about it, because another computer can publish a new revision at any time.
    `ending`, the rule unless the machine has to be `running`: the lease is only brought to its end. For that the
    original draft, its machine and the owner are proof enough, so that its owner can always stop it. The revision is
    None if the draft is gone, or if the configuration was deleted under a machine that still runs.
    `renewing`: the same proof of a machine that may be away. The service renews the grant of an offline machine
    (seen 2026-12-27), and an outage of an hour must not cost the lease."""
    from .cloud_worker_env import SHARE_PRIVATE, ConfigService
    from .env_access import _verified_computers

    ending = not (running or renewing) if ending is None else ending
    receipt = local(manager, worker, row, retiring=not running)
    draft, env = identities(row)
    config = row["environment_config_id"]
    require(
        row.get("draft_id", draft) == draft and row.get("environment_id", env) == env,
        "Create response differs from lease identities.",
    )
    service = ConfigService(manager.asb)
    started = None if ending else start_publication(receipt, config)
    require(env not in _verified_computers(manager.backend), "Draft matches an account computer.")
    status = environment_status(manager, row, env, running=running)
    if running:
        require(
            status.get("phase") == "running" and status.get("status") == "connected" and not status.get("failure"),
            "Compute draft is unavailable: the service reports the machine as "
            f"{status.get('phase') or 'unknown'}, connection {status.get('status') or 'unknown'}.",
            # The platform stops a machine for minutes and starts it again. Only a deleted one never comes back.
            "machine_deleted" if status.get("phase") == "deleted" else CONTAINER_STOPPED,
        )
    else:
        require(identity(status.get("phase")), "Missing original environment phase.")
        # A renewal brings even a deleted machine back. This read comes right before it and costs no request more.
        require(
            not renewing or status["phase"] != "deleting",
            "The service is deleting the machine of this lease.",
            "machine_deleted",
        )
        if status["phase"] == "deleted":
            # Onboarding may time out after status has already confirmed deletion.
            record_deleted(manager, worker, row)
            require(not renewing, "The service deleted the machine of this lease.", "machine_deleted")
    req = {"environment_config_id": config, "draft_id": draft}
    try:
        reply = service._call("READ_ONBOARDING", req)
    except AsbRpcError as exc:
        if not ending or not absent(exc):
            raise
        # A stopped machine whose grant is over never comes back, whoever dropped its draft.
        gone = row.get("discard_ack") or (grant_ended(row) and confirmed_expiry(row, row["compute"]["grant"] + 60))
        ended = status["phase"] == "deleted" or (status["phase"] in PHASE_STOPPED and gone)
        cfg = surviving_configuration(service, config)
        if not ended and cfg is not None:
            raise
        current = cfg.get("draft") if cfg else None
        if "guest_options" in row["compute"] and current is not None and field(current, "id", draft) == draft:
            raise BridgeError(
                "The configuration still references the original guest draft.",
                code="environment_unverified",
                details={"cleanup_wait": True},
            ) from exc
        local(manager, worker, row, retiring=not running)
        return None, status
    live = field(reply, "config")
    info = field(live, "draft")
    require(
        field(live, "is_owner") is True
        and live.get("id") == config
        and (ending or field(live, "share_settings") == SHARE_PRIVATE),
        "Draft owner or sharing changed.",
    )
    require(
        field(live, "environment_id") == env
        and field(info, "id") == draft
        and (ending or field(info, "base_version_id") == started["version"]),
        "Draft allocation changed.",
    )
    for obj in (reply, live, info):
        check_binding(obj, config, env, draft)
    rev = field(info, "revision")
    require(re.fullmatch("[0-9]{1,20}", str(rev)) and int(rev) < 2**64, "Invalid draft revision.", "unreadable_answer")
    local(manager, worker, row, retiring=not running)
    return int(rev), status


def access(manager, worker, row, *, admitting=False):
    """Ownership, snapshot and the key of the platform's own SSH server. Returns that key.

    The platform makes a new one at each start of the container. So another key is accepted by an admission
    (`admitting`), after the proof that this is our machine in a new boot. Everybody else hears that it restarted. In
    the same boot another key is a refusal."""
    from .compute_portal import host_key_pin

    proof(manager, worker, row, running=True)
    lease_manifest(manager, row)
    local(manager, worker, row)
    pin = host_key_pin(manager.service, row["environment_id"])
    if row["state"] == "running" and row["compute"].get("portal_host_key") != pin:
        from .compute_session import new_boot

        restarted = new_boot(manager, worker, row)
        if not admitting:
            raise restarted
    local(manager, worker, row)
    return pin


def access_of_admitted(manager, worker, row):
    """`access` for a command of the user on an admitted lease: its three reads run side by side, as in the live proof
    of every login (compute_admission.live_proof). It only says yes. After any fault, and for another key of the
    platform, `access` asks again in its own order and decides."""
    from .compute_portal import host_key_pin

    if row["compute"].get("admission") != "admitted":
        return access(manager, worker, row)
    with ThreadPoolExecutor(3) as pool:
        reads = [
            pool.submit(copy_context().run, read)
            for read in (
                lambda: host_key_pin(manager.service, row["environment_id"]),
                lambda: lease_manifest(manager, row),
                lambda: proof(manager, worker, row, running=True),
            )
        ]
    if any(read.exception() for read in reads) or reads[0].result() != row["compute"].get("portal_host_key"):
        return access(manager, worker, row)
    local(manager, worker, row)
    return reads[0].result()


def record_deleted(manager, worker, row):
    from .compute_admission import record_failure

    member = row["compute"]
    if (
        "admission" in member
        and not member.get("replaced")
        and (row.get("state") == "running" or member.get("proof") or member.get("tickets"))
    ):
        record_failure(manager, worker, row, ConfirmedRefusal("Original compute draft was deleted."))


FINAL_COPY_ATTEMPTS = 3
FINAL_COPY_PATIENCE_S = 120
FAILURES = (BridgeError, OSError, ValueError, TimeoutError, ConnectionError)
UNREACHABLE_MARKERS = (
    "ConnectionRefusedError",
    "Connection refused",
    "FileNotFoundError",
    "guest supervisor",
    "Checkpoint connection lost",
)


def redact_detail(exc):
    from .errors import redact_text

    return redact_text(str(exc))[:300]


def guest_unreachable(exc):
    """The guest supervisor or its transport is gone, as opposed to a refused or replaced lease."""
    from .compute_admission import unavailable

    return unavailable(exc) or any(marker in str(exc) for marker in UNREACHABLE_MARKERS)


def could_log_in(member):
    """Protect work from the first usable login, even if the rest of admission failed."""
    return bool(member.get("usable_at") or member.get("admitted_at") or member.get("admission") == "admitted")


def abandon_final_copy(manager, worker, row, exc, now=None):
    """Bound the final checkpoint so an unreachable guest cannot block retirement forever (CMP-24).

    A guest that never offered login gets one unreachable attempt. A guest that offered a login, even if it
    is being certified again now, gets FINAL_COPY_ATTEMPTS attempts over at
    least FINAL_COPY_PATIENCE_S.
    Returns the recorded reason, or None to keep retrying (or to raise a refusal that is not a transport loss)."""
    if not guest_unreachable(exc):
        return None
    member = row["compute"]
    now = time.time() if now is None else now
    if not could_log_in(member):
        return "never_admitted_guest_unreachable"
    attempts = member.get("final_copy_failures", 0) + 1
    first = member.setdefault("final_copy_first_failure", now)
    member["final_copy_failures"] = attempts
    manager._store(worker, row)
    if attempts >= FINAL_COPY_ATTEMPTS and now - first >= FINAL_COPY_PATIENCE_S:
        return "guest_unreachable"
    return None


def retirement_proof(manager, worker, row):
    from .compute_admission import authority_check

    with authority_check(manager, worker, row):
        return proof(manager, worker, row)


def final_copy_open(manager, worker, row):
    """The outputs still have to be copied before this lease may be discarded."""
    from .compute_checkpoint import verified_final_copy

    member = row["compute"]
    return bool(
        member.get("checkpoint_required")
        and not member.get("incomplete_copy")
        and not row.get("discard_ack")
        and not verified_final_copy(manager, worker, row)
    )


def own_discard(row):
    """The service acknowledged a discard that this lease sent. Somebody else can have dropped the draft, too."""
    return row.get("discard_ack") is True and row.get("discard_revision") is not None


def draft_ended(manager, row, status):
    """The end of a guest whose draft the service still shows. It does so for good, in the same words as for a living
    one, and it accepts a second discard (measured 2026-12-26). So waiting for the draft to go cannot end.

    What proves the end: the service itself calls exactly this machine `deleted`, and it acknowledged our discard. The
    configuration is asked, too, but it can only object: it named no draft for a living machine either."""
    import httpx

    from .cloud_worker_env import ConfigService

    if status.get("phase") != "deleted" or status.get("inferred") or not own_discard(row):
        return False
    draft, env = identities(row)
    service = ConfigService(manager.asb)
    try:
        cfg = surviving_configuration(service, row["environment_config_id"]) or {}
        named = field(cfg, "draft")
        places = (field(named, "environment_id"), field(cfg, "environment_id")) if named else ()
        return not named or field(named, "id") != draft and env not in places
    except (*FAILURES, httpx.HTTPError):
        return False  # Without this answer it waits as before. A fault of this program is raised, so that it is seen.


def stop(manager, worker, row):
    saved = row["compute"].get("saved_source")
    saved = saved if isinstance(saved, dict) else {}
    if row["compute"].get("replacement_access") and (saved.get("replacement") or {}).get("id") != row["compute"].get(
        "replacement_retire"
    ):
        raise BridgeError(
            f"External access handover is pending. Resume dot_bridge compute replace {row['compute']['replacement_access']}.",
            code="replacement_pending",
        )
    if isinstance(saved, dict) and "replacement" in saved and not row.get("discard_ack"):
        from .compute_replace_work import candidate
        from .compute_writers import activity

        # Includes later timer reaps. Protect the positive verification through the
        # discard RPC, even if the command that requested retirement has disappeared.
        with activity(manager, candidate(saved["replacement"]), "verified-copy"):
            return _stop(manager, worker, row)
    return _stop(manager, worker, row)


def _stop(manager, worker, row):
    from . import compute_writers
    from .compute_admission import authority_check
    from .compute_session import is_surely_empty
    from .env_access import lifecycle
    from .found_container import confirm, text

    settle_lost_create(manager, worker, row)
    if undispatched(row):
        slot = manager._reservation(row)
        with manager.lock, slot.mutex:
            receipt = check_row(manager, worker, row)
            require(receipt["publication"]["config"] == row.get("environment_config_id"), "Compute config changed.")
            held = slot.holder() or {}
            if held.get("worker") == worker or held.get("session") == worker:
                local(manager, worker, row, slot=slot)
                require(
                    slot.release(session=worker, worker=worker, stopped=True, provisioned=False) == "released",
                    "Pre-create reservation release unconfirmed.",
                )
                manager._remove_released(slot, worker)
            elif slot.released(worker, worker):
                manager._remove_released(slot, worker)
            else:
                # A later release can replace last_release. No create was sent and
                # no current or retiring entry may still name this handle.
                require(not slot.owns(worker), "The original reservation is still held.")
                manager._store(worker, None)
        found = {"left_alone": text(row)} if row.get("create_look") else {}
        if until := row["compute"].get("unseen_until"):
            found = {"left_alone": unseen_text(until) + " You can start again now."}
        return {"worker": worker, "lifecycle": lifecycle(row["created"], "released", "draft"), **found}
    guest = "guest_options" in row["compute"]
    replaced = bool(row["compute"].get("replaced"))
    # Why no final copy can be taken, if so. A machine that has ended has no files to read.
    skip = bool(row["compute"].get("skip_final_copy"))
    lost = "skipped_by_user" if skip else "new_disk" if is_surely_empty(row["compute"]) else None
    terminal_loss = False
    step("checking the service's record of the lease")
    if guest or row["compute"].get("checkpoint_required"):
        _, observed = retirement_proof(manager, worker, row)
        ended = has_ended(
            manager, worker, row, observed.get("phase"), patience=not replaced
        )  # The end was decided before.
        terminal_loss = observed.get("phase") in PHASE_STOPPED
        if terminal_loss and not ended and not skip and final_copy_open(manager, worker, row):
            compute_writers.begin_cleanup(row)
            row["compute"]["final_copy"] = False
            for name in ("final_copy_failures", "final_copy_first_failure"):
                row["compute"].pop(name, None)  # Nothing is known yet about the machine that comes back.
            manager._store(worker, row)
            message = (
                "The platform stopped the container before its lease ended, and can start it again with its files. "
            )
            if replaced:
                message += "The timer retries the final copy if the replacement returns during its grant."
            else:
                until = clock_text(row["compute"]["stopped_since"] + STOPPED_PATIENCE_S)
                message += (
                    f"The lease timer then copies the outputs and ends the lease. At {until} it ends it without a copy."
                )
            raise BridgeError(
                message,
                code="cloud_env_offline",
                details={"reason": CONTAINER_STOPPED},
            )
        if terminal_loss:
            lost = "guest_deleted" if guest and observed["phase"] == "deleted" else "environment_" + observed["phase"]
        if terminal_loss and row["compute"].get("guest_node") and "saved_source" not in row["compute"]:
            from .compute_guest_tailnet import retire

            with authority_check(manager, worker, row):
                retire(manager, worker, row, terminal=True)
    if row["compute"].get("checkpoint_required"):
        from .compute_checkpoint import copy_outputs, incomplete_final_copy, verified_final_copy
        from .compute_maintenance import ensure_for_leases, long_work, time_for_repair

        local(manager, worker, row, retiring=True)
        if not verified_final_copy(manager, worker, row):
            compute_writers.begin_cleanup(row)
            row["compute"]["final_copy"] = False
            manager._store(worker, row)
            if lost:
                row["compute"]["incomplete_copy"] = incomplete_final_copy(manager, worker, row, reason=lost)
            elif not row["compute"].get("incomplete_copy"):
                if not time_for_repair():
                    # Too short to start a guest or to finish a copy. An attempt that fails for that reason would
                    # count, and the machine would be given up while its files can be read.
                    ensure_for_leases(manager)
                    raise BridgeError(
                        "The lease timer copies the outputs and then ends the lease.", code="cleanup_pending"
                    )
                compute_writers.check_final_copy(manager, worker, row)
                step("copying the declared outputs")
                before = row["compute"].get("checkpoint") or {}
                try:
                    with long_work():
                        receipt = copy_outputs(manager, worker, row, **({"salvage": True} if replaced else {}))
                except FAILURES as exc:
                    if replaced:
                        raise  # The copy failed on a live replacement. Only its owner can waive it.
                    reason = abandon_final_copy(manager, worker, row, exc)
                    if reason is None:
                        raise
                    row["compute"]["incomplete_copy"] = incomplete_final_copy(
                        manager, worker, row, reason=reason, detail=redact_detail(exc)
                    )
                else:
                    if replaced and not receipt["files"] and before.get("files"):
                        # A new, empty workspace never takes the place of the copy that has the files.
                        row["compute"]["incomplete_copy"] = incomplete_final_copy(
                            manager, worker, row, reason="lease_workspace_empty"
                        )
                    else:
                        row["compute"].update(checkpoint=receipt, final_copy=True)
            manager._store(worker, row)

    step("ending the machine")
    rev, status = retirement_proof(manager, worker, row)
    guarded = "saved_source" in row["compute"]
    if (
        guarded
        and not row.get("discard_ack")
        and (row["compute"].get("guest_node") or status["phase"] in PHASE_STOPPED)
    ):
        from .compute_save import check_before_discard

        check_before_discard(manager, worker, row)
    if (not terminal_loss or guarded) and row["compute"].get("guest_node"):
        from .compute_guest_tailnet import retire

        with authority_check(manager, worker, row):
            retire(manager, worker, row, **({"terminal": True} if terminal_loss else {}))
    row["draft_id"], row["environment_id"] = identities(row)
    compute_writers.begin_cleanup(row)
    # Without a draft nothing can be discarded, and a stopped machine can come back until its grant is over.
    unproven = (
        rev is None
        and status["phase"] in PHASE_STOPPED - {"deleted"}
        and not own_discard(row)
        and not (grant_ended(row, 0) and grant_over(manager, row))
    )
    if rev is None and status["phase"] in PHASE_STOPPED:
        row["discard_ack"] = True  # Another computer or the web page of the service dropped the draft.
        row.pop("discard_revision", None)  # So it is no answer to a discard of ours (own_discard).
    stopped = status["phase"] in PHASE_STOPPED
    unreachable = rev is None and not stopped and status["phase"] != "deleted"
    if unreachable:
        row["cleanup_reason"] = CONFIGURATION_DELETED
    manager._store(worker, row)
    if unreachable:
        raise BridgeError(
            deleted_text(row["compute"].get("grant")),
            code="cleanup_pending",
            details={"cleanup_wait": True, "reason": CONFIGURATION_DELETED},
        )
    # A guest whose machine ended by itself still has its draft. Without a discard nobody would ever drop it.
    kept = "guest_options" in row["compute"] and not row.get("discard_ack")
    if status["phase"] != "deleted" or rev is not None and (status.get("inferred") or kept):
        if not row.get("discard_ack"):
            from .cloud_worker_env import ConfigService
            from .compute_revive import wait_for_renewal

            wait_for_renewal(manager, worker, row)
            confirm(manager, worker, row)
            if status["phase"] == "running":
                compute_writers.check_final_copy(manager, worker, row)
            if guarded:
                from .compute_save import check_before_discard

                check_before_discard(manager, worker, row)
            # A retry reads the original draft again before accepting a fresh revision.
            row["discard_revision"] = rev
            manager._store(worker, row)
            local(manager, worker, row)
            with authority_check(manager, worker, row):
                ConfigService(manager.asb)._call(
                    "DISCARD_ONBOARDING",
                    dict(
                        environment_config_id=row["environment_config_id"],
                        draft_id=row["draft_id"],
                        expected_revision=rev,
                    ),
                )
            row["discard_ack"] = True
            manager._store(worker, row)
        try:
            with authority_check(manager, worker, row):
                if stopped:
                    status = environment_status(manager, row, row["environment_id"], running=False)
                else:
                    status = manager._wait(row["environment_id"], starting=False)
        except BridgeError as exc:
            from .compute_errors import Outcome, classify_failure

            if row.get("discard_ack") and classify_failure(exc) == Outcome.TRANSIENT:
                raise BridgeError(
                    "Discard acknowledged. Waiting for the original environment to stop.",
                    code=exc.code,
                    details={"cleanup_wait": True},
                ) from exc
            raise
        if status.get("phase") == "deleted":
            record_deleted(manager, worker, row)
    # The service can keep an environment as stopped after it dropped the draft. It runs nothing and is ours no more.
    ended = {"deleted"} | (PHASE_STOPPED if row.get("discard_ack") else set())
    require(status.get("phase") in ended, "Original draft deletion is unconfirmed.")
    if "guest_options" in row["compute"]:
        revision, terminal = retirement_proof(manager, worker, row)
        listed = revision is not None
        if terminal.get("phase") not in ended or listed and not draft_ended(manager, row, terminal):
            raise BridgeError(
                "Waiting for the end of the original guest draft.",
                code="environment_unverified",
                details={"cleanup_wait": True},
            )
        if listed:
            row["compute"]["draft_listed"] = row["draft_id"]  # For the receipt of the release.
            manager._store(worker, row)
    from .direct_tailnet import retire as retire_road

    retire_road(manager, worker, row)
    if "admission" in row["compute"]:
        from .compute_keys import erase

        local(manager, worker, row, retiring=True)
        erase(manager.home, worker)
    slot = manager._reservation(row)
    with manager.lock, slot.mutex:
        local(manager, worker, row, retiring=True, slot=slot)
        if not slot.released(worker, worker):
            row.update(release_pending=True, last_phase="deleted")
            manager._store(worker, row)
            require(
                slot.release(session=worker, worker=worker, stopped=True, provisioned=True) == "released",
                "Compute reservation release unconfirmed.",
            )
        manager._remove_released(slot, worker, confirmed_compute=not unproven and status.get("phase") == "deleted")
    from . import compute_maintenance

    if not compute_maintenance._in_timer:
        compute_maintenance.ensure_for_leases(manager)  # It looks at the ended machine again (compute_revive).
    if row["compute"].get("incomplete_copy"):
        status = {**status, "incomplete_copy": row["compute"]["incomplete_copy"]}
    if unproven:
        status = {**status, "left_alone": unproven_text(row["compute"].get("grant"))}
    return {
        **status,
        "checkpoint": row["compute"].get("checkpoint"),
        "worker": worker,
        "lifecycle": lifecycle(row["created"], "released", "draft"),
    }
