# SPDX-License-Identifier: 0BSD
"""Admission, comparison and guarded cleanup for the four leases in a replacement batch."""

from contextvars import ContextVar
import threading
import time
from types import SimpleNamespace

from . import compute_admission, compute_fitness, compute_fleet, compute_fleet_look as look
from .compute_network import MEASURE_REQUESTS, targets
from .compute_draft import create_unconfirmed, service_time
from .compute_job import disk_mark
from .compute_session import alias_of
from .errors import BridgeError


# HTTP gateways set this for the current call. A direct client has no gateway account policy.
purchase_check = ContextVar("replacement_purchase_check", default=None)


def owned(rows, name, ident):
    for worker, row in rows.items():
        member = row.get("compute") or {}
        if alias_of(member) == name:
            if member.get("replacement_id") != ident or member.get("fleet") != ident:
                raise BridgeError(
                    f"Another operation owns {name}. Inspect its lease with dot_bridge compute status {name}.",
                    code="conflict",
                )
            return worker
    return None


def turned_away(source, speed):
    """The address refuses the source and this candidate with the same answer. That says nothing about a machine."""
    seen = [(one.get("download") or {}) for one in (source, speed)]
    codes = {str(one.get("code")) for one in seen}
    refused = all(one.get("state") == "unavailable" for one in seen)
    return refused and len(codes) == 1 and codes.pop() in ("401", "403", "404", "410", "429", "451")


def clean(speed, expected, source=None):
    net = speed.get("network") or {}
    download = speed.get("download") or {}
    return bool(
        speed.get("boot")
        and expected > 0
        and (net.get("asked") or 0) >= expected
        # One lost answer among hundreds happens on a good machine too.
        and 100 * (net.get("failed", expected) + net.get("slow", expected)) <= net["asked"]
        and (
            (download.get("state") == "complete" and (download.get("mb_s") or 0) > 0)
            or (source is not None and turned_away(source, speed))
        )
    )


def guest_options(member):
    if "guest_options" not in member:
        return {}
    options = member["guest_options"]
    persistent = options.get("persistent", False)
    return {
        "fallback": True,
        "via": "warp" if member.get("guest_route", {}).get("way") == "warp" else "out",
        "persistent": persistent,
        "enrollment_optional": not persistent,
        **options,
    }


def same_kind(source, dest):
    if ("guest_options" in source) != ("guest_options" in dest):
        return False
    if "guest_options" not in source:
        return True
    original, candidate = guest_options(source), guest_options(dest)
    for key in ("net", "via", "fallback", "size", "ram_percent", "persistent", "enrollment_optional"):
        if original.get(key) != candidate.get(key):
            return False

    def capacity(member):
        plan = member.get("guest_allocation") or {}
        return (
            plan.get("cpus", 0),
            plan.get("mem_mib", 0),
            max(plan.get("disk_bytes", 0), (member.get("machine") or {}).get("image_bytes", 0)),
        )

    return all(0 < old <= new for old, new in zip(capacity(source), capacity(dest), strict=True))


def select(source, speeds, causes, *, expected=None, clone=False):
    """A 20 percent improvement in the affected measurement, or clean probes after a corroborated network fault."""
    expected = source["network"]["asked"] if expected is None else expected
    network = "network" in causes or "download" in causes
    choices = []
    baseline = source.get("download") or {}
    for name, speed in speeds.items():
        if not clean(speed, expected, source):
            continue
        download = speed["download"]
        rate = download.get("mb_s") or 0
        if download["target"] != baseline.get("target"):
            continue
        cpu = speed["seconds"]
        if clone:
            choices.append(((cpu, -rate), name))
            continue
        if ("slow" in causes or not network) and cpu > 0.8 * source["seconds"]:
            continue
        if "download" in causes and (not baseline.get("mb_s") or rate < 1.25 * baseline["mb_s"]):
            continue
        choices.append(((-rate, cpu) if network else (cpu, -rate), name))
    return min(choices)[1] if choices else None


def resume_start(manager, worker, name, ident, *, before_purchase=None, say=lambda text: None):
    """Only a positive create receipt or proof that the request never left permits progress here."""
    from . import compute_draft

    with manager._operation(worker):
        row = manager.record(worker)
        if not row or owned({worker: row}, name, ident) != worker or row.get("state") != "starting":
            raise BridgeError(
                "The candidate start changed. Resume the replacement to inspect its receipt.", code="conflict"
            )
        if manager._stop_request(worker).exists():
            raise BridgeError(
                "The candidate has a stop request. Inspect its status before resuming.", code="lease_closing"
            )
        compute_draft.local(manager, worker, row)
        member = row["compute"]
        if "direct_tailnet" in member:
            raise BridgeError(
                "A direct tailnet request is unsettled. See dot_bridge compute list.",
                code="replacement_access_in_use",
            )
        if not member.get("response"):
            if not compute_draft.undispatched(row) or member.get("rejected"):
                raise BridgeError(
                    "The candidate create request has no confirmed response. Inspect its lease status before resuming.",
                    code="cleanup_pending",
                )
            from .compute_maintenance import before_purchase as check_timer

            check_timer(manager.home, say)
            with compute_admission.authority_check(manager, worker, row):
                if before_purchase:
                    before_purchase()
                manager._create(None, row, lambda: manager._store(worker, row))
        row["draft_id"], row["environment_id"] = compute_draft.identities(row)
        manager._store(worker, row)
        manager._ready_container(worker, row, manager._reservation(row))
        if manager._stop_request(worker).exists():
            raise BridgeError(
                "The candidate has a stop request. Inspect its status before resuming.", code="lease_closing"
            )
        row["state"] = "running"
        manager._store(worker, row)


def taken(member, ident):
    return (
        member.get("replacement_id") == ident
        and (member.get("fleet_was") or {}).get("list") == ident
        and not member.get("fleet")
    )


def mark_gone(manager, item, slot):
    """This machine has no record any more. Its release receipt says whether the service confirmed the end."""
    receipt = manager.released_status(slot["handle"]) or {}
    confirmed = receipt.get("status") == "released" and item.get("id") and receipt.get("replacement_id") == item["id"]
    slot["ended" if confirmed else "unconfirmed"] = True


def unavailable(manager, item):
    """A lost or claimed handle cannot participate again. Send its siblings to guarded cleanup."""
    for slot in item["candidates"].values():
        if not (handle := slot.get("handle")):
            continue
        row = manager.record(handle)
        if row is None:
            item["outcome"] = "candidate_unconfirmed"
            mark_gone(manager, item, slot)
            return True
        if item.get("id") and taken(row.get("compute") or {}, item["id"]):
            slot["kept"] = True
            item["outcome"] = "conflict"
            item["detail"] = (
                f"The candidate {handle} is in use and still costs. The source kept its name. "
                "Inspect the leases with dot_bridge compute list."
            )
            return True
    return False


def admit(manager, item, save, say=lambda text: None, *, source=None):
    if item.get("outcome"):
        return  # A sibling saved the refusal before the stage advanced. Only cleanup remains.
    member = source
    if member is None:
        row = manager.record(item["handle"])
        if row is None:
            item["outcome"] = "source_gone"
            return
        member = row["compute"]
        if item.get("operation") != "clone":
            from .compute_exchange import require_recovery

            require_recovery(manager, row)
    before_purchase = purchase_check.get()
    guest = guest_options(member)
    writing = threading.RLock()  # One receipt for all four. Each start writes its handle there before it is sent.
    broken = {}
    closed = False

    def settled(name):
        """False if this recorded candidate rules out the whole batch. Then nothing more may be paid."""
        slot = item["candidates"][name]
        handle = owned(manager.records(), name, item["id"])
        if slot.get("handle") and not handle and manager.record(slot["handle"]) is None:
            slot["unconfirmed"] = True
            item["outcome"] = "candidate_unconfirmed"
            return False
        if slot.get("handle") and slot["handle"] != handle:
            raise BridgeError(
                f"The recorded candidate {name} changed. Inspect it with dot_bridge compute list.", code="conflict"
            )
        row = manager.record(handle) if handle else None
        if row and (create_unconfirmed(row) or row.get("state") == "cleanup_pending"):
            slot["handle"] = handle
            item["outcome"] = "candidate_unconfirmed"
            return False
        # An interrupted start may have no guest to ask yet. Admission finishes it with the current kit.
        if (
            row
            and (slot.get("ready") or (row.get("state") == "running" and compute_admission.was_admitted(row)))
            and source is None
            and item.get("operation") != "clone"
        ):
            from .compute_exchange import require_recovery

            require_recovery(manager, row)
        return True

    def one(name):
        slot = item["candidates"][name]

        def write(**fields):  # No other start may change the receipt while it is written.
            with writing:
                if closed:
                    raise InterruptedError("Candidate admission was interrupted. Resume the replacement.")
                slot.update(fields)
                save()

        handle = owned(manager.records(), name, item["id"])
        row = manager.record(handle) if handle else None
        if row and row.get("state") == "starting":
            write(handle=handle)
            resume_start(manager, handle, name, item["id"], before_purchase=before_purchase, say=say)
        if handle and slot.get("ready"):
            return
        if not handle and item.get("target") == "--unfit":
            current = (manager.record(item["handle"]) or {}).get("compute", {})
            if not compute_fitness.verdict(current, time.time()):
                item["outcome"] = "no_longer_unfit"
                return
        args = SimpleNamespace(
            name=None if handle else name,
            lease_name=None,
            resume=handle,
            config_name=None,
            group="none",
            plain="guest_options" not in member,
            net=guest.get("net"),
            via=guest.get("via"),
            guest_fallback=guest.get("fallback", True),
            size=guest.get("size"),
            ram_percent=guest.get("ram_percent"),
            persistent_tailnet=guest.get("persistent"),
            enrollment_optional=guest.get("enrollment_optional", not guest.get("persistent")),
            direct_tailnet="direct_tailnet" in member,
            session_bound=member.get("session_bound", False),
            ttl="2h" if source is not None else str(max(1, int(item["deadline"] - service_time()))),
            output=member.get("outputs"),
            route=member.get("route_requested", "auto"),
            fleet=item["id"],
            replacement_id=item["id"],
            announce=say,
        )

        def bind(worker):
            previous = slot.get("handle")
            if previous and previous != worker:
                raise BridgeError(
                    "A candidate already has a dispatch receipt. Inspect the recorded lease before resuming.",
                    code="conflict",
                )
            write(handle=worker)

        args.on_compute_claim = bind
        launcher = manager
        if member.get("tailscale_credential_file") and not getattr(manager, "tailscale_credential_file", None):
            from copy import copy

            launcher = copy(manager)
            launcher.tailscale_credential_file = member["tailscale_credential_file"]
        if before_purchase and not handle:
            before_purchase()
        report, code = compute_admission.launch(launcher, args)
        handle = owned(manager.records(), name, item["id"])
        write(**({"handle": handle} if handle else {}))
        if code or not handle:
            if report.get("cause") == "lease_timer_incompatible":
                raise BridgeError(
                    report["detail"],
                    code=report["reason"],
                    details={"reason": report["cause"], "next_argv": report["next_argv"]},
                )
            if not handle and report.get("reason") in {"compute_slot_held", "cloud_env_busy", "cloud_env_capacity"}:
                item["outcome"] = "no_capacity"
                return
            from .compute_calls import scrub

            reason = scrub(
                report.get("detail")
                or report.get("error")
                or report.get("cause")
                or report.get("reason")
                or "No admission receipt"
            )
            operation = "clone" if item.get("operation") == "clone" else "replacement"
            raise BridgeError(
                f"Admission of {name} was not confirmed: {reason.rstrip('.')}. Resume the {operation} to check it.",
                code=report.get("reason") or "allocation_refused",
            )
        disk = disk_mark(manager.record(handle)["compute"])[1]
        if not disk:
            raise BridgeError(
                f"The disk of {name} could not be verified. Inspect it with dot_bridge compute status {name}.",
                code="environment_unverified",
            )
        write(ready=True, disk=disk)

    def start(name):
        try:
            one(name)
        except BaseException as exc:  # noqa: BLE001 - told below, when no start is left alone
            broken[name] = exc

    for name in item["names"]:
        item["candidates"].setdefault(name, {})
    if unavailable(manager, item) or not all(settled(name) for name in item["names"]):
        return
    # A guest needs up to ten minutes. One after the other they would cost most of an hour, all of it paid.
    began = time.monotonic()

    def tick(done):
        ready = sum(bool(slot.get("ready")) for slot in item["candidates"].values())
        say(f"{ready} of {len(item['names'])} candidates ready, {round((time.monotonic() - began) / 60)} min so far")

    try:
        look.side_by_side(start, item["names"], len(item["names"]), tick=tick)
    finally:
        # Daemon threads can outlive Ctrl-C and the plan lock. Drain a save already in progress and fence later ones.
        with writing:
            closed = True
    for name in item["names"]:
        if name in broken:
            raise broken[name]


def measure(manager, item):
    if item.get("outcome") or unavailable(manager, item):
        return
    old = item["handle"]
    row = manager.record(old)
    if row is None:
        item["outcome"] = "source_gone"
        return
    member = row["compute"]
    urls, download = member.get("probe_urls"), member.get("download_url")

    def probe(handle):
        return look.measure(manager, handle, urls, download)[1]

    expected = MEASURE_REQUESTS // len(targets(urls)) * len(targets(urls))
    handles = {name: slot["handle"] for name, slot in item["candidates"].items()}
    observations = look.side_by_side(probe, [old, *handles.values()], len(handles) + 1)
    source = observations[old]
    if isinstance(source, Exception):
        raise source
    incomplete = []
    for handle in handles.values():
        speed = observations[handle]
        if isinstance(speed, Exception):
            raise speed
        if not clean(speed, expected, source):
            incomplete.append(handle)
    if incomplete:
        observations.update(look.side_by_side(probe, incomplete, len(incomplete)))
    for sample in observations.values():
        if isinstance(sample, Exception):
            raise sample
    rows = manager.records()
    verdicts = compute_fitness.assess(manager, rows, measured=observations)
    causes = set((verdicts.get(old) or {}).get("causes", {}))
    item["measured_causes"] = sorted(causes)
    item["source_probe_at"] = source.get("at")
    choices = {}
    evidence = {}
    for name, handle in {old: old, **handles}.items():
        speed = observations[handle]
        fits = same_kind(member, rows.get(handle, {}).get("compute", {}))
        faults = sorted((verdicts.get(handle) or {}).get("causes", {}))
        evidence[name] = dict(
            cpu_s=speed["seconds"],
            mb_s=(speed.get("download") or {}).get("mb_s"),
            clean=clean(speed, expected, source),
            same_kind=fits,
            faults=faults,
        )
        if handle != old and fits and not faults:
            choices[name] = speed
    item["measurements"] = evidence
    if item.get("target") == "--unfit" and not causes:
        item["outcome"] = "no_longer_unfit"
        return
    item["winner"] = select(source, choices, causes, expected=expected, clone=item.get("operation") == "clone")
    if not item["winner"]:
        item["outcome"] = "no_better_machine"


def spares(manager, item, save):
    first_error = None
    for name, slot in item["candidates"].items():
        handle = slot.get("handle")
        if not handle or name == item.get("winner") or slot.get("ended") or slot.get("kept") or slot.get("unconfirmed"):
            continue

        try:
            settle_spare(manager, item, handle, slot)
        except (BridgeError, OSError, ValueError) as exc:
            first_error = first_error or exc
            continue
        save()
    if first_error:
        raise first_error


def settle_spare(manager, item, handle, slot):
    def claimed():
        member = (manager.record(handle) or {}).get("compute") or {}
        return taken(member, item["id"])

    if claimed():
        slot["kept"] = True
    else:
        try:
            compute_fleet.end_one(manager, SimpleNamespace(ident=item["id"]), handle)
        except BridgeError:
            if not claimed():
                raise
            slot["kept"] = True
        else:
            receipt = manager.released_status(handle) or {}
            if receipt.get("replacement_id") != item["id"] or receipt.get("status") != "released":
                if manager.record(handle) is not None:
                    raise BridgeError(
                        f"The spare {handle} has no matching release receipt. Check dot_bridge compute list before resuming.",
                        code="cleanup_pending",
                    )
                # Another program ended it, for example an older lease timer, which leaves no such receipt. None will
                # ever come. Waiting for it would keep this and every other replacement of the profile shut for good.
                slot["unconfirmed"] = True
                return
            slot["ended"] = True
