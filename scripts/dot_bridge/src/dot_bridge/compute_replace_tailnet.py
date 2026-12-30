# SPDX-License-Identifier: 0BSD
"""Move a guest MagicDNS name between two independently enrolled, pinned devices."""

import re
import time

from . import compute_guest, compute_guest_tailnet as guest, tailnet_worker as tw
from .compute_fleet_look import change
from .compute_replace_work import candidate
from .errors import BridgeError


class AccessPending(BridgeError):
    """Only locally authored diagnostics can be saved to the preflight receipt."""

    code = "replacement_unverified"


def pending(detail):
    raise AccessPending(detail + " Resume the replacement.")


def binding(member):
    rec = member.get("guest_node") or {}
    device = rec.get("device_ref")
    name = rec.get("hostname") or (member.get("uml_identity") or {}).get("name")
    if not (
        device
        and name
        and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", name)
        and tw.sha(device) == rec.get("node_sha")
        and tw.sha(name) == rec.get("host_sha")
        and rec.get("tag")
        and not rec.get("verified_gone")
    ):
        pending("The guest has no confirmed enrollment receipt.")
    return dict(device=device, name=name, tag=rec["tag"])


def observed(service, node):
    devices = service.require_api().list_devices()
    ours = [d for d in devices if tw._device_id(d) == node["device"]]
    if len(ours) != 1 or ours[0].get("tags") != [node["tag"]]:
        pending("The tailnet cannot confirm the recorded device ID and access tag.")
    return ours[0], devices


NAME_WAIT_S = guest.NODE_WAIT_S


def propagating():
    raise BridgeError(
        "The published name has not reached the expected device. Resume the replacement.",
        code="replacement_name_propagating",
    )


def public_name(node):
    return node.get("dns_label", node["name"])


def confirm(service, node, name, *, hostname=None):
    device, devices = observed(service, node)
    fqdn = name + "." + node["suffix"]
    owners = [tw._device_id(d) for d in devices if str(d.get("name")).rstrip(".").lower() == fqdn.lower()]
    if owners != [node["device"]] or device.get("hostname") != (hostname or name):
        propagating()
    try:
        peers = service.pc.status()
    except tw.TailnetUnavailable as exc:
        if exc.reason in ("pc_tailscale_missing", "pc_tailscale_not_running"):
            return  # The authoritative directory binds the full DNS name even on a PC outside the tailnet.
        raise
    visible = [
        p
        for p in [peers.get("Self") or {}, *(peers.get("Peer") or {}).values()]
        if str(p.get("DNSName")).rstrip(".").lower() == fqdn.lower()
    ]
    if (
        len(visible) != 1
        or visible[0].get("ID") != node["device"]
        or visible[0].get("Tags") != [node["tag"]]
        or not visible[0].get("Online")
    ):
        propagating()


def await_name(service, node, name):
    deadline = time.monotonic() + NAME_WAIT_S
    while True:
        try:
            return confirm(service, node, name)
        except BridgeError as exc:
            remaining = deadline - time.monotonic()
            if exc.code != "replacement_name_propagating" or remaining <= 0:
                raise
            time.sleep(min(2, remaining))


def describe(service, member):
    node = binding(member)
    if node["tag"] != service.config.tag:
        pending("Restore the enrollment credential and tag used by the source.")
    device, _ = observed(service, node)
    label, _, suffix = str(device.get("name")).rstrip(".").partition(".")
    if not suffix or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label):
        pending("The tailnet did not return a usable DNS name for the guest.")
    node.update(suffix=suffix, dns_label=label)
    confirm(service, node, label, hostname=node["name"])
    return node


def preflight(manager, member, ident):
    if "guest_node" not in member:
        return None
    try:
        step = "read the source device with its enrollment credential"
        service = guest.workers(manager, member)
        node = describe(service, member)
        api = service.require_api()
        # A read-only inventory token can list devices but cannot enroll the batch.
        step = "mint a one-use key with the source access tag"
        kid, secret = api.mint_key(
            node["tag"],
            expiry_s=60,
            description="compute replacement preflight",
            persistent=bool(member["guest_node"].get("persistent")),
        )
        del secret
        step = "confirm revocation of the preflight enrollment key"
        if not kid or api.revoke_key(kid) not in (200, 204, 404):
            pending("The tailnet could not confirm revocation of the preflight key.")
    except (BridgeError, OSError, ValueError) as exc:
        detail = (
            str(exc)
            if isinstance(exc, AccessPending)
            else f"The tailnet could not {step}. Check the enrollment credential and source device."
        )
        raise BridgeError(detail, code="replacement_access_in_use") from exc
    return dict(node, parked="swap-old-" + ident)


def prepare(manager, item):
    source = (manager.record(item["handle"]) or {}).get("compute")
    if not source:
        pending("The source lease disappeared. Inspect the recorded handles.")
    old = item.get("tailnet")
    if not old and not source.get("guest_node"):
        return
    if not old or binding(source)["device"] != old["device"]:
        pending("The source enrollment changed during replacement.")
    dest = (manager.record(candidate(item)) or {}).get("compute")
    if not dest:
        pending("The candidate lease disappeared. Inspect the recorded handles.")
    new = describe(guest.workers(manager, dest), dest)
    if (
        new["tag"] != old["tag"]
        or new["suffix"] != old["suffix"]
        or new["device"] == old["device"]
        or public_name(new) in (public_name(old), old["parked"])
        or new["name"] == old["parked"]
    ):
        pending("The candidate needs an independent enrollment in the same tailnet with the source access tag.")
    confirm(guest.workers(manager, source), old, public_name(old), hostname=old["name"])
    item["candidate_node"] = new


# Check the stable identity inside the guest before touching its local daemon.
RENAME = """
import json, os, subprocess, sys
from pathlib import Path
cli = str(Path.home() / ".dtn/bin/tailscale")
device, tag, before, after = sys.argv[1:]
state = json.loads(subprocess.check_output([cli, "status", "--json", "--peers=false"]))
me = state["Self"]
if state["BackendState"] != "Running" or me["ID"] != device or me.get("Tags") != [tag]:
    sys.exit(2)
if me.get("HostName") == after:
    sys.exit(0)
if me.get("HostName") != before:
    sys.exit(3)
os.execv(cli, [cli, "set", "--hostname=" + after])
"""


def move(manager, item, *, park):
    if not (old := item.get("tailnet")):
        return
    from .compute_replace_end import released

    if manager.record(item["handle"]) is None and released(manager, item):
        if not park:
            rename(manager, item, source=False, ended=True)
        return
    if park:
        return rename(manager, item, source=True)
    # A previous failed claim may have restored the public label, even if
    # the process died before it could record the source rename.
    rename(manager, item, source=True)
    try:
        rename(manager, item, source=False)
    except (BridgeError, OSError, ValueError) as failure:
        # A lost reply may mean the candidate already owns the name. Only
        # restore it after a fresh directory read shows no other owner.
        try:
            rename(manager, item, source=True, restore=True)
        except NameTaken:
            raise
        except (BridgeError, OSError, ValueError):
            raise failure
        pending(f"The candidate could not claim {public_name(old)}. The source regained that tailnet name.")


class NameTaken(AccessPending):
    pass


def rename(manager, item, *, source, restore=False, ended=False):
    old, new = item["tailnet"], item["candidate_node"]
    handle = item["handle"] if source else candidate(item)
    row = manager.record(handle) or {}
    member = row.get("compute", {})
    from .compute_replace_end import identity

    identity(row, handle, item["disk"] if source else item["candidates"][item["winner"]]["disk"], source=False)
    if member.get("replacement_retire" if source else "replacement_receipt") != item["id"]:
        pending("The alias transfer receipt changed.")
    node = old if source else new
    target = old["parked"] if source and not restore else public_name(old)
    if binding(member)["device"] != node["device"]:
        pending("The selected guest device changed.")
    service = guest.workers(manager, member)
    if not source and not ended:
        confirm(service, old, old["parked"])
    current, devices = observed(service, node)
    fqdn = target + "." + node["suffix"]
    for device in devices:
        owner = tw._device_id(device)
        if owner == node["device"] or str(device.get("name")).rstrip(".").lower() != fqdn.lower():
            continue
        if restore and owner == new["device"]:
            pending("The candidate name still needs confirmation.")
        label = str(device.get("hostname") or "")
        label = label if re.fullmatch(r"[a-zA-Z0-9.-]{1,100}", label) else "device"
        ident = owner if re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", owner or "") else "unknown ID"
        raise NameTaken(
            f"Tailnet name {fqdn} is held by {label} ({ident}). Resolve the name conflict and repeat the replacement."
        )
    before = current.get("hostname")
    allowed = {node["name"], public_name(old)} if source else {node["name"]}
    if restore:
        allowed = {old["parked"]}
    if before != target and before in allowed:
        reply = compute_guest.direct(
            manager, row, ["python3", "-IB", "-c", RENAME, node["device"], node["tag"], before, target]
        )
        if reply.get("exit_code") != 0:
            pending("The verified guest could not set its tailnet hostname.")
    try:
        await_name(service, node, target)
    except BridgeError as exc:
        if exc.code == "replacement_name_propagating":
            raise BridgeError(
                f"The tailnet has not confirmed {target} on the recorded device. Check that its DNS name follows its hostname, then resume the replacement.",
                code=exc.code,
            ) from exc
        raise

    def remember(member):
        if binding(member)["device"] != node["device"]:
            pending("The enrollment changed before its name receipt was written.")
        member["guest_node"].update(hostname=target, host_sha=tw.sha(target))

    if binding(member)["name"] != target:
        change(manager, handle, remember)


def verify(manager, item):
    if old := item.get("tailnet"):
        member = (manager.record(candidate(item)) or {}).get("compute", {})
        new = item["candidate_node"]
        if binding(member)["device"] != new["device"] or binding(member)["name"] != public_name(old):
            pending("The candidate lost its tailnet name receipt.")
        confirm(guest.workers(manager, member), new, public_name(old))


def undo_clone(manager, item, *, source):
    """Restore the original hostname and confirm its directory name after an interrupted clone handover."""
    handle = item["handle"] if source else candidate(item)
    member = manager.record(handle)["compute"]
    from .compute_replace_work import recorded_disk

    recorded_disk(manager, item, handle)
    node = item["tailnet" if source else "candidate_node"]
    if binding(member)["device"] != node["device"]:
        pending("The enrolled device changed before cancellation.")
    service = guest.workers(manager, member)
    current, devices = observed(service, node)
    target = public_name(node)
    if any(
        tw._device_id(d) != node["device"] and str(d.get("name")).lower().rstrip(".") == target + "." + node["suffix"]
        for d in devices
    ):
        pending("Another device owns the original name.")
    before = current.get("hostname")
    if before != node["name"]:
        if before not in (item["tailnet"]["parked"], public_name(item["tailnet"])):
            pending("The device has an unexpected hostname.")
        reply = compute_guest.direct(
            manager,
            manager.record(handle),
            ["python3", "-IB", "-c", RENAME, node["device"], node["tag"], before, node["name"]],
        )
        if reply.get("exit_code") != 0:
            pending("The device could not restore its hostname.")
    confirm(service, node, target, hostname=node["name"])

    def remember(m):
        if binding(m)["device"] != node["device"]:
            pending("The enrollment changed during cancellation.")
        m["guest_node"].update(hostname=node["name"], host_sha=tw.sha(node["name"]))

    change(manager, handle, remember)
