# SPDX-License-Identifier: 0BSD
"""The direct road of a leased machine into the tailnet: faster than its own Tailscale, never the only way (#191).

The service can run its own Tailscale node beside a container (cloud_vpn). Only outward, only TCP: the container asks it
with HTTP CONNECT at proxy:8088, and it goes over direct UDP. Programs of the machine take it for tailnet addresses and
fall back to the machine's own Tailscale for each connection (tailnet_dial). A guest's router has a rule for it.

A container whose node is lost has no internet at all. So this is off unless the user asks, and most of this module
looks after that node. Its notes are in row["compute"]["direct_tailnet"], written before each step.
"""

import json
import re
import time
from collections import Counter
from contextlib import suppress
from pathlib import Path

from . import compute_session
from . import tailnet_worker as tw
from .catalog import read_home_config
from .cloud_vpn import CloudVpn
from .compute_draft import local, require, service_time
from .compute_errors import stderr_detail
from .errors import AsbRpcError, BridgeError

NODE_WAIT_S, OBSERVE_S = 90, 300
FAILURES = (Exception,)
NO_INTERNET = (
    "The container has no internet, because its direct connection to the tailnet is lost. Save your work, then run "
    "dot_bridge compute repair LEASE --restart. It starts the container again without that connection, which ends "
    "every program in it."
)


GONE = (
    "The container was started again, and the key of its node was for one start. The direct connection is gone for "
    "this lease. The container's own Tailscale works as before."
)


PASST = (
    "A guest with the network passt cannot use the direct way into the tailnet, and its internet would depend on it."
)


class RoadUnavailable(BridgeError):
    code = "direct_tailnet_unavailable"

    def __init__(self, reason, text):
        super().__init__(text, details={"reason": reason})


def notes(row):
    found = row["compute"].get("direct_tailnet")
    return {} if found is None else found


def asked(home, option, network=None):
    """`compute up --direct-tailnet`, or the setting of the profile. Read before anything is allocated."""
    if network == "passt" and option:
        raise BridgeError(PASST + " Use --net podnet.", code="invalid_input")
    config = (read_home_config(home).get("dot_bridge") or {}).get("compute") or {}
    choice = config.get("direct_tailnet", "off")
    if choice not in ("auto", "off"):
        raise BridgeError("dot_bridge.compute.direct_tailnet must be auto or off.", code="invalid_input")
    return bool(option) or choice == "auto" and network != "passt"


def order(manager, worker, row):
    """At the start of a lease: store one key, and start the container again with it. True: it was told to, so look at
    it before anything else happens in it. A fault is in the notes. `state` is `on` only once the node is there."""
    from .compute_guest_tailnet import workers
    from .compute_record import step

    note, told = notes(row), False
    note["state"] = "off"
    try:
        ours = workers(manager, row["compute"])
        api = ours.require_api()
        step("asking for the direct tailnet road")
        cloud, ids = CloudVpn(manager.asb), (row["environment_config_id"], row["draft_id"])
        state = cloud.read(*ids)
        cloud.require_offer(state)
        now = service_time()
        note.update(tag=ours.config.tag, asked=now, key_expires=now + ours.config.key_expiry_s)
        manager._store(worker, row)
        local(manager, worker, row)
        kid, key = api.mint_key(ours.config.tag, expiry_s=ours.config.key_expiry_s, description="dot_bridge direct")
        try:
            note.update(key_id=kid, vpn=True)  # Also if an answer is lost: the container itself tells later.
            manager._store(worker, row)
            state = cloud.save(*ids, key, state)
        except FAILURES:
            with suppress(*FAILURES):
                api.revoke_key(kid)
            raise
        finally:
            del key
        told = True
        cloud.restart(*ids, state)
    except FAILURES as exc:
        note.update(why(exc))
    manager._store(worker, row)
    return told


def settled(manager, row, wait, done, before=None):
    """Look until the container answers with one of the words, and is not the one with the boot id `before`."""
    until = time.monotonic() + wait
    while True:
        word, boot = certain(manager, row)
        if (word in done and boot != before) or time.monotonic() >= until:
            return word, boot
        time.sleep(3)


def arrived(manager, worker, row):
    """After `order`: wait until the container with the node runs. If the node does not come, take the VPN away. Nothing
    runs in the container yet, and one with a normal internet is better."""
    from .compute_guest_tailnet import workers

    note = notes(row)
    word, note["boot"] = settled(manager, row, NODE_WAIT_S, ("up",))
    try:
        if word != "up":
            raise RoadUnavailable("no_node", "The service's node did not join the tailnet.")
        ours, others, until = workers(manager, row["compute"]), Counter(), time.monotonic() + NODE_WAIT_S
        while not claim(manager, row, ours, others):
            if time.monotonic() >= until:
                raise RoadUnavailable("node_unknown", "The container's own node was not found in the tailnet.")
            time.sleep(3)
        if "guest_options" in row["compute"] and not note["names"]:
            raise RoadUnavailable("no_names", "A guest takes the direct way by name, and this tailnet has no names.")
        note.update(state="on", reason=None, detail=None)
    except FAILURES as exc:
        note.update(why(exc))
        if word != "no_node":
            detach(manager, row, note)
    manager._store(worker, row)


def detach(manager, row, note):
    """Start the container again without the VPN. That gives it back the platform's own internet."""
    cloud, ids = CloudVpn(manager.asb), (row["environment_config_id"], row["draft_id"])
    before = look_from(manager, row)[1]
    for _ in range(2):
        with suppress(AsbRpcError):  # The answer can be lost while the container starts again. The container tells.
            cloud.restart(*ids, cloud.read(*ids), detach=True)
        if settled(manager, row, NODE_WAIT_S, ("no_node",), before)[0] == "no_node":
            note.update(state="off", vpn=False)
            return
    raise RoadUnavailable(
        "no_internet",
        "The container did not come back without the VPN, so it has no internet.",
    )


def heal(manager, worker, row, *, force=False):
    """A restart by the platform starts the node without a working key, because each key is for one start, and then the
    machine has no internet. So take the VPN away. The programs have ended with that restart, and this comes before
    anything starts in the container. True: it was started again.

    Never otherwise: each look that ends without a repair notes the present container, and from then on it belongs to
    its user (`force`, `compute repair --restart`). A container that is not known, or that is silent, is not started
    again. `healing` lasts until a repair has ended, so that a killed one goes on. Not with `force`: programs of the
    user can run then, and a command that the user ended must not go on later."""
    from .compute_maintenance import long_work, time_for_repair
    from .compute_record import step

    note = notes(row)
    if not note.get("vpn"):
        return False
    word, boot = certain(manager, row)
    if word is None:
        # Nothing may start in it before this is clear.
        raise BridgeError("The container does not answer yet.", code="cloud_env_offline")
    untouched = bool(note.get("healing")) or note.get("boot") not in (None, boot)
    if word != "lost" or not (force or untouched):
        if repaired := word == "no_node" and note.get("reason") == "no_internet":
            note.update(vpn=False, state="off", reason="node_lost", detail=GONE)  # Killed after its last step.
        if untouched or repaired or not note.get("boot"):
            note.update(boot=boot, healing=False)
            manager._store(worker, row)
        return False
    if not time_for_repair():  # The timer has the time for it. Nothing starts in the container until then.
        raise BridgeError("The container is about to be started again by the timer.", code="cloud_env_offline")
    note.update(boot=boot, healing=untouched, state="off", reason="no_internet", detail=NO_INTERNET)
    manager._store(worker, row)
    step("the container has lost its tailnet node and its internet; starting it again without the node")
    try:
        with long_work():
            detach(manager, row, note)
        note.update(reason="node_lost", detail=GONE)
    except FAILURES:
        # NO_INTERNET stands, with the command for it. The container can be another one now, and the caller goes on to
        # start programs in it. So note it, or that it is unknown.
        word, note["boot"] = certain(manager, row)
        if word == "no_node":
            note.update(vpn=False, reason="node_lost", detail=GONE)
    note["healing"] = False
    manager._store(worker, row)
    return not note["vpn"]


def why(exc):
    reason = getattr(exc, "details", {}).get("reason") or getattr(exc, "code", type(exc).__name__)
    return {"reason": reason, "detail": stderr_detail(str(exc)) if isinstance(exc, BridgeError) else reason}


def claim(manager, row, ours, others):
    """Find the node of this machine, also if several join in the same minutes: the node of a machine refuses its own
    address by a word of its own. `others` counts the looks at which a device was not it: one can be wrong, three are
    not, and a look without a clear answer does not count. Nothing is guessed."""
    note = notes(row)
    for device in ours.require_api().tagged_devices(note["tag"]):
        ident, name = tw._device_id(device), str(device.get("hostname") or "")
        made, address = tw._parse_iso(device.get("created")), tw.peer_addr({"TailscaleIPs": device.get("addresses")})
        if (
            others[ident] >= 3
            or not (made and address and note["asked"] - 120 <= made <= note["key_expires"] + 120)
            or name.startswith("dot-")
            or compute_session.GUEST_NAME.fullmatch(name)
        ):
            continue
        word = look_from(manager, row, f"{address}:443")[0]
        if word == "own":
            suffix = re.fullmatch(r"[a-z0-9-]+\.([a-z0-9.-]+\.ts\.net)", str(device.get("name")))
            note.update(node_sha=tw.sha(ident), device_ref=ident, names=suffix and suffix[1])
            return True
        others[ident] += word == "other"
    return False


def remove(ours, note):
    """Revoke the key and delete the node, and prove both. A node that never told itself apart is left to Tailscale: it
    is ephemeral, and it was gone 13 s after its machine (measured)."""
    api = ours.require_api()
    if note.get("key_id") and service_time() < note["key_expires"]:
        require(api.revoke_key(note["key_id"]) in (200, 204, 404), "The key of the direct road was not revoked.")
    if note.get("node_sha"):
        gone = ours._delete_node({k: note[k] for k in ("node_sha", "device_ref", "tag")})
        require(gone.get("verified_gone") is True, "The node of the direct road is still listed.")


def left(home):
    return home / ".dot_bridge" / "tailnet" / "left"


def retire(manager, worker, row):
    """At the end of a lease. What Tailscale does not take now is left for `tailnet reap`. Never holds the lease."""
    from .compute_guest_tailnet import workers
    from .sessions import _atomic_write_json

    note = notes(row)
    if "asked" not in note:
        return
    try:
        remove(workers(manager, row["compute"]), note)
    except FAILURES:
        with suppress(OSError):
            _atomic_write_json(left(manager.home) / f"{worker}.json", note)


def reap(ours, *, dry_run=False):
    """For `tailnet reap`: nodes and keys that the end of a lease could not remove."""
    out = {"found": 0, "removed": 0, "failed": 0}
    for path in left(ours.home).glob("env-*.json"):
        out["found"] += 1
        with suppress(*FAILURES):
            if not dry_run:
                remove(ours, json.loads(path.read_text(encoding="utf8")))
                path.unlink()
                out["removed"] += 1
    out["failed"] = 0 if dry_run else out["found"] - out["removed"]
    return out


# --- the machine ------------------------------------------------------------------------------------------------------

# Two words: has this container a VPN and an internet, and which container is it. Measured 2026-12-25: without a VPN
# nothing listens at 8088. A VPN without a working node says vpn_not_ready there, and the platform's proxy says 503 "VPN
# DNS or routing is unavailable" for every name. If the node was deleted, only the proxy says it. With an address: is
# it the one of this container's own node?
LOOK = """
import socket,sys
OTHER=b"connection timeout",b"connection failure",b"vpn_no_ipv4"
WORDS=(*OTHER,b"vpn_not_ready",b"vpn_protected_destination",b"VPN DNS or routing")
def ask(port,target):
    with socket.create_connection(("proxy",port),5) as s:
        s.settimeout(20)  # A target that the policy closes takes 5 s.
        s.sendall(f"CONNECT {target} HTTP/1.1\\r\\nHost: {target}\\r\\n\\r\\n".encode())
        got=b""
        try:
            while b" 200" not in got[:13] and not any(w in got for w in WORDS) and (more:=s.recv(4096)):
                got+=more
                s.settimeout(2)
        except TimeoutError: pass
        return got
def look():
    if sys.argv[1:]:
        got=ask(8088,sys.argv[1])
        if b"vpn_protected_destination" in got: return "own"
        return "other" if b" 200" in got[:13] or any(w in got for w in OTHER) else "unknown"
    try: got=ask(8088,"1.1.1.1:443")
    except ConnectionRefusedError: return "no_node"
    except OSError: got=b""
    try: return "lost" if b"vpn_not_ready" in got or b"VPN DNS or routing" in ask(8080,"pypi.org:443") else "up"
    except OSError: return "up"
print(look(),open("/proc/sys/kernel/random/boot_id").read().strip())
"""
MATCH = ",".join([*(f"100.{n}.*" for n in range(64, 128)), "*.ts.net"])
SSH_CONFIG = f"""# Written by dot_bridge: ssh, scp, rsync and git reach the tailnet over the direct road, else over this
# machine's own Tailscale.
Match host "{MATCH}"
    ProxyCommand ~/.local/bin/dbr-dial '%h' %p
"""
INSTALL = """
import os,sys,tempfile
from pathlib import Path
os.umask(0o077)
def put(path,data,mode):
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile("wb",dir=path.parent,delete=False) as f: f.write(data)
    os.chmod(f.name,mode)
    os.replace(f.name,path)
home,lines=Path.home(),b"Match all\\nInclude dot-bridge-tailnet.conf\\n"
put(home/".local/bin/dbr-dial",sys.argv[1].encode(),0o755)
put(home/".ssh/dot-bridge-tailnet.conf",sys.argv[2].encode(),0o600)
config=home/".ssh/config"
old=config.read_bytes() if config.exists() else b""
if old and not old.endswith(b"\\n"): old+=b"\\n"
# At the end: there ssh knows the address behind a name of the user, and what the user set before counts first.
if lines not in old.replace(b"\\r\\n",b"\\n"):
    mode=config.stat().st_mode & 0o7777 if config.exists() else 0o600
    put(config.resolve(),old+lines,mode)
"""


def look_from(manager, row, *address):
    """(no_node, up or lost, boot id). (None, None): the container does not answer, for example because it starts."""
    try:
        argv = ["python3", "-IB", "-c", LOOK, *address]
        reply = manager.service.execute(row["environment_id"], argv, cwd="/tmp", timeout_ms=60000)
        word, boot = str(reply.get("stdout", "")).split()
        return word, boot
    except FAILURES:
        return None, None


def certain(manager, row):
    """`look_from`, for a decision. A node that starts can refuse a connection for a moment, and after `no_node` nobody
    looks after the lease any more. So that answer must be the same twice, else it is none."""
    found = look_from(manager, row)
    if found[0] == "no_node":
        time.sleep(3)
        return found if look_from(manager, row) == found else (None, None)
    return found


def install(manager, row):
    """The dial program and the lines for ssh, in the container where the user's programs run."""
    program = Path(__file__).with_name("tailnet_dial.py").read_text(encoding="utf8")
    argv = ["python3", "-IB", "-c", INSTALL]
    if "guest_options" in row["compute"]:
        from .compute_guest import direct

        program = program.replace('NODE = ("proxy", 8088)', "NODE = None")
        reply = direct(manager, row, [*argv, program, SSH_CONFIG], timeout_ms=30000)
    else:
        reply = manager.service.execute(row["environment_id"], [*argv, program, SSH_CONFIG], timeout_ms=30000)
    require(reply.get("exit_code") == 0, "The dial program could not be written on the container.")


def names(row):
    """For the guest's router: the end of our tailnet's names. None: no road."""
    return notes(row).get("names") if notes(row).get("state") == "on" else None


def observe(manager, worker, row, *, first=False):
    """Part of an admission and of a timer visit: measure the road, and tell a lost node. Never raises."""
    from .compute_guest_tailnet import workers

    note = notes(row)
    if not note.get("vpn") or not first and 0 <= time.time() - note.get("seen", 0) < OBSERVE_S:
        return
    try:
        if first and note["state"] == "on":
            install(manager, row)
        word, _ = certain(manager, row)
        if word == "lost":
            note.update(path="off", reason="no_internet", detail=NO_INTERNET)
        elif word == "no_node" and note.get("reason") == "no_internet":
            note.update(vpn=False, state="off", reason="node_lost", detail=GONE)
        elif word == "up" and note["state"] == "on":
            note.update(path=workers(manager, row["compute"]).pc.path(note["node_sha"]), reason=None, detail=None)
    except FAILURES as exc:
        note.update(why(exc))
    note["seen"] = time.time()
    with suppress(*FAILURES):
        manager._store(worker, row)


def report(row):
    """direct or relayed as this PC measured it, up if it could not measure it, or off, with a reason."""
    note = notes(row)
    state = (note.get("path") or "up") if note.get("state") == "on" else "off"
    if state != "off" and row["compute"].get("guest_net") == "passt":  # Podnet did not start in this guest.
        return {"state": "off", "reason": "guest_network", "detail": PASST}
    return {"state": state, **{k: note[k] for k in ("reason", "detail") if note.get(k)}}
