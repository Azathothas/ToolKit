"""Enroll the actual UML guest through its verified SSH session, and retire its recorded device."""

import json
import re
import secrets
import socket
import time
from contextlib import suppress

from websockets.exceptions import ConnectionClosedError

from . import compute_session
from . import tailnet_worker as tw
from .compute_draft import local, require
from .compute_record import step
from .compute_transport import CHUNK
from .errors import BridgeError

# The owned guest serializes handoff and cancellation through the single armed
# entry. A persistent receipt distinguishes a cancelled handoff from a lost disk.
HANDOFF = """
import os,re,sys
from pathlib import Path
action,marker=sys.argv[1:3]
if not re.fullmatch("[0-9a-f]{32}",marker): raise ValueError("invalid enrollment marker")
root=Path.home()/".local/state/dot-bridge-enrollments"/marker
if action=="arm":
    root.mkdir(mode=0o700,parents=True,exist_ok=False)
    (root/"armed").touch(mode=0o600,exist_ok=False)
else:
    target={"join":"dispatched","cancel":"cancelled"}[action]
    if action!="cancel" or not (root/target).is_file():
        (root/"armed").rename(root/target)
fd=os.open(root,os.O_DIRECTORY)
try: os.fsync(fd)
finally: os.close(fd)
if action=="join":
    ts=str(Path.home()/".dtn/bin/tailscale")
    os.execv(ts,[ts,"up","--auth-key=file:/dev/stdin","--hostname="+sys.argv[3],
                 "--advertise-tags="+sys.argv[4],"--ssh","--accept-dns=false","--accept-routes=false","--timeout=120s"])
print(marker+" "+action)
"""


# Does Tailscale work from the guest without our own relay? The platform's proxy takes the upgrade to DERP away, so 101
# from a DERP server of the public map says that the connection is end to end. No proxy settings are used here.
DERP_PROBE = """
import http.client, itertools, json, ssl
def get(host, path, **headers):
    connection = http.client.HTTPSConnection(host, timeout=8, context=ssl.create_default_context())
    connection.request("GET", path, headers=headers)
    return connection.getresponse()
def direct():
    try:
        regions = json.loads(get("controlplane.tailscale.com", "/derpmap/default").read(1 << 20))["Regions"].values()
    except (OSError, ValueError, LookupError, http.client.HTTPException):
        return False
    for region in itertools.islice(regions, 4):
        try:
            if get(region["Nodes"][0]["HostName"], "/derp", Upgrade="DERP", Connection="Upgrade").status == 101:
                return True
        except (OSError, LookupError, http.client.HTTPException):
            continue
    return False
print("direct" if direct() else "relayed")
"""
NODE_WAIT_S = 30
RESTART_NODE = (
    'sh "$HOME/.dtn-tailbridge" cloud stop --prefix "$HOME/.dtn"; '
    'sh "$HOME/.dtn-tailbridge" cloud start --prefix "$HOME/.dtn"'
)


def owned_devices(api, record):
    """Tagged devices of this enrollment: by its custom attribute, or by its fresh hostname when the key was
    minted without attributes (CMP-26)."""
    devices = api.tagged_devices(record["tag"])
    if record.get("attribute_bound") is False:
        return [
            tw._device_id(d)
            for d in devices
            if isinstance(d.get("hostname"), str) and tw.sha(d["hostname"]) == record.get("host_sha")
        ]
    return [tw._device_id(d) for d in devices if api.enrollment_id(tw._device_id(d)) == record["enrollment_id"]]


def workers(manager, member):
    path = getattr(manager, "tailscale_credential_file", None) or member.get("tailscale_credential_file")
    config = tw.TailnetConfig.from_env(path)
    return tw.TailnetWorkers(manager.home, manager.asb, config, backend=manager.backend)


def asked(manager, member):
    """The guest is in a tailnet, or can join one now. Without that its router opens no WARP session, which would also
    register a device. The credential is tried before, not only looked for."""
    if (member.get("guest_node") or {}).get("node_sha"):
        return True
    try:
        service = workers(manager, member)
        service.require_api().tagged_devices(service.config.tag)
        return True
    except (BridgeError, OSError, ValueError):
        return False


def settle(manager, worker, row):
    """After the enrollment: WARP stays only for a guest that has a node now. The router starts again if that changes
    something, and the guest goes on. A failure here refuses nothing: the next pass repeats it."""
    from . import compute_guest

    member = row["compute"]
    wish = "yes" if (member.get("guest_node") or {}).get("node_sha") else "no"
    if member.get("tailnet_wish") == wish:
        return
    step("opening WARP for the tailnet" if wish == "yes" else "closing WARP: the guest is in no tailnet")
    observed = compute_guest.seen(manager, worker, row, "up", DOT_BRIDGE_GUEST_TAILNET=wish)
    member["tailnet_wish"] = wish
    if any(observed.get(key) != member["ssh"].get(key) for key in ("pid", "birth")):
        require(compute_guest.router_only(member["ssh"], observed), "Guest listener changed.")
        compute_guest.follow(member, observed)
        manager._store(worker, row)
        compute_session.start_portal(manager, worker, row)
    manager._store(worker, row)


def enroll(manager, worker, row, route):
    member = row["compute"]
    persistent = member["guest_options"].get("persistent", False)
    service = workers(manager, member)
    try:
        api = service.require_api()
    except tw.TailnetUnavailable as exc:
        optional = not persistent and member["guest_options"].get("enrollment_optional", True)
        if not optional or member.get("guest_node") or exc.reason != "oauth_file_not_configured":
            raise
        return "unconfigured"
    cfg = service.config
    host = member["uml_identity"]["name"]
    confirmed = bool((member.get("guest_node") or {}).get("node_sha"))

    def step_failed(what):
        """The user can change or remove what the node needs. For an enrolled guest that closes this route, not the
        lease."""
        require(confirmed, what)
        raise BridgeError(
            f"{what} The tailnet route is out; the portal route is not affected.",
            code="upstream_unavailable",
            details={"reason": "guest_node_step_failed"},
        )

    def ssh(argv, *, data=None, timeout=180):
        result = compute_session.ssh(
            manager, worker, row, route, argv, input=data, capture_output=True, timeout=timeout
        )
        if result.returncode == 255:
            raise ConnectionError("Guest enrollment SSH transport unavailable.")
        if result.returncode:
            step_failed("A step for the tailnet node failed in the guest.")
        return result.stdout

    def managed(record, native_ids, stock):
        from .compute_guest import KIT

        config = dict(files=record.get("managed", {}), helper=tw.ID_HELPER, native_ids=native_ids, stock=stock)
        code = (KIT / "managed.py").read_text(encoding="utf8")
        receipts = json.loads(ssh(["python3", "-IB", "-c", code], data=json.dumps(config).encode()))
        names = {"environment.sh"} if native_ids else {"environment.sh", "ssh-user-bin/id"}
        require(
            isinstance(receipts, dict)
            and set(receipts) == names
            and all(re.fullmatch("[a-f0-9]{64}", digest) for digest in receipts.values()),
            "Unverified persistent tailnet files.",
        )
        return receipts

    status = '"$HOME/.dtn/bin/tailscale" status --json'

    def facts_now(wait=0):
        """The node's own view, waiting up to `wait` seconds for it to run."""
        until = time.monotonic() + wait
        while True:
            result = compute_session.ssh(
                manager, worker, row, route, ["sh", "-c", status], capture_output=True, timeout=180
            )
            if result.returncode == 255:
                raise ConnectionError("Guest enrollment SSH transport unavailable.")
            facts = tw._self_facts(json.loads(result.stdout) if result.returncode == 0 else {})
            if facts["backend"] == "Running" or time.monotonic() >= until:
                return facts
            time.sleep(3)

    def relay():
        """Our own control relay is the fallback: empty while Tailscale works from the guest without it."""
        if not cfg.control_relay or ssh(["/usr/bin/python3", "-I", "-c", DERP_PROBE]).strip() == b"direct":
            return ""
        return cfg.control_relay

    def install_node(control_relay):
        script = tw.INSTALL_SCRIPT
        if persistent:
            script = script.replace("--ephemeral --persistence none", "--persistence required")
        fallback = cfg.fallback
        argv = [
            "sh",
            "-c",
            script,
            "_",
            cfg.tailbridge_url,
            cfg.tailbridge_sha256,
            host,
            cfg.tag,
            control_relay,
            "1" if cfg.derp_ws_stock else "0",
            *((fallback[1], fallback[2]) if fallback else ("", "")),
            "compute",
        ]
        # Compute reconciles compatibility files through verified atomic replacements.
        result = compute_session.ssh(manager, worker, row, route, argv, input=None, capture_output=True, timeout=360)
        if result.returncode == 255:
            raise ConnectionError("Guest enrollment SSH transport unavailable.")
        if result.returncode:
            # Fixed words of INSTALL_SCRIPT.
            told = re.findall(rb"^(?:REASON|STEP)=([a-z0-9_]{1,40})$", result.stdout, re.M)
            reason = told[-1].decode() if told else f"exit {result.returncode}"
            if reason.startswith("missing_"):
                name = reason.removeprefix("missing_")
                step_failed(f"The tailnet node needs {name} in the guest: sudo apt-get install {name}.")
            step_failed(f"The installer of the tailnet node failed in the guest ({reason}).")
        return result.stdout

    record = member.get("guest_node")
    if record and record.get("node_sha"):
        current = facts_now()
        if current["backend"] != "Running":
            # A node whose first try met a network that was not up yet can stay in NoState for good (#160).
            ssh(["sh", "-c", RESTART_NODE])
            current = facts_now(NODE_WAIT_S)
        if current["backend"] != "Running" and persistent and not record.get("relayed", True) and relay():
            # It was enrolled without our relay, and the way it used is gone.
            install_node(cfg.control_relay)
            record["relayed"] = True
            manager._store(worker, row)
            current = facts_now(NODE_WAIT_S)
        if current["node_id"] and tw.sha(current["node_id"]) != record["node_sha"]:
            raise compute_session.Replaced(
                "UML tailnet identity changed.",
                code="environment_replaced",
                details={"reason": "replaced", "changed": ["tailnet_node"]},
            )
        if current["backend"] != "Running" or not current["node_id"]:
            raise BridgeError(
                f"The guest's tailnet node is in state {current['backend'] or 'unknown'} after a restart of the node. "
                "The tailnet route is out; the portal route is not affected.",
                code="upstream_unavailable",
                details={"reason": "guest_node_offline"},
            )
        require(
            current["tags"] == [cfg.tag] and service._confirm_owned(current["node_id"], host, cfg.tag),
            "UML tailnet ownership changed.",
        )
        if "managed" not in record:
            # Existing installations need capability detection from the pinned installer.
            facts = (
                ssh(
                    [
                        "sh",
                        "-c",
                        'f="$HOME/.dtn-tailbridge"; sha256sum "$f"; '
                        'grep -q TAILBRIDGE_ID_HELPER "$f" && echo ids; '
                        'grep -q -- --derp-ws-stock "$f" && echo stock; true',
                    ]
                )
                .decode()
                .splitlines()
            )
            require(
                facts and facts[0].split()[0] in {cfg.tailbridge_sha256, cfg.fallback_sha256},
                "Installed tailbridge pin changed.",
            )
            native_ids, stock = "ids" in facts, cfg.derp_ws_stock and "stock" not in facts
        else:
            native_ids, stock = record["native_ids"], record["stock"]
        receipts = managed(record, native_ids, stock)
        local(manager, worker, row)
        record.update(managed=receipts, native_ids=native_ids, stock=stock)
        manager._store(worker, row)
        return "joined"
    require(not record, "Unsettled guest enrollment. Reap the recorded lease before another enrollment.")
    devices = api.tagged_devices(cfg.tag)
    require(not any(d.get("hostname") == host for d in devices), "Guest tailnet hostname already exists.")
    if persistent:
        ssh(["sudo", "loginctl", "enable-linger", "agent"])
    control_relay = relay()
    installed = install_node(control_relay)
    native = re.search(rb"^NATIVE=stock:([01]),ids:([01])$", installed, re.M)
    require(native, "Unverified tailbridge capabilities.")
    native_ids = native[2] == b"1"
    stock = cfg.derp_ws_stock and native[1] == b"0"
    receipts = managed({}, native_ids, stock)
    if not native_ids or stock:
        ssh(["sh", "-c", RESTART_NODE])
    local(manager, worker, row)
    record = {
        "enrollment_id": secrets.token_hex(16) if persistent else None,
        "delivery": "not_dispatched",
        "host_sha": tw.sha(host),
        "tag": cfg.tag,
        "persistent": persistent,
        "relayed": bool(control_relay),
        "managed": receipts,
        "native_ids": native_ids,
        "stock": stock,
        "key_expires": time.time() + cfg.key_expiry_s,
    }
    member["guest_node"] = record
    manager._store(worker, row)
    if persistent:
        marker = record["enrollment_id"]
        armed = ssh(["python3", "-IB", "-c", HANDOFF, "arm", marker])
        require(armed.decode().strip() == marker + " arm", "Guest enrollment handoff was not armed.")
        record["guarded_handoff"] = True
        manager._store(worker, row)
    kid, key = api.mint_key(
        cfg.tag,
        expiry_s=cfg.key_expiry_s,
        description="compute guest",
        persistent=persistent,
        enrollment_id=record["enrollment_id"],
    )
    # Only the addressed guest's client receives the one-use credential on its encrypted session's stdin.
    # Never put it in a remote/local file, environment, argv, exception detail or lease receipt.
    try:
        local(manager, worker, row)
        # Without custom device attributes (a paid Tailscale feature) the device is found by its fresh hostname.
        bound = getattr(api, "last_mint_attributed", record["enrollment_id"] is not None)
        record.update(
            key_id=kid,
            key_expires=time.time() + cfg.key_expiry_s,
            delivery="pending",
            attribute_bound=bound is not False,
        )
        manager._store(worker, row)
        ssh(
            ["python3", "-IB", "-c", HANDOFF, "join", marker, host, cfg.tag]
            if persistent
            else [
                "sh",
                "-c",
                'exec "$HOME/.dtn/bin/tailscale" up --auth-key=file:/dev/stdin --hostname="$1" '
                '--advertise-tags="$2" --ssh --accept-dns=false --accept-routes=false --timeout=120s',
                "_",
                host,
                cfg.tag,
            ],
            data=key.encode("ascii"),
        )
    except Exception as exc:
        # Journal a failed delivery before a second failure in key cleanup can mask it.
        from .compute_admission import record_failure

        if "admission" in member:
            record_failure(manager, worker, row, exc)
        raise
    finally:
        del key
        if kid:
            api.revoke_key(kid)
    current = tw._self_facts(json.loads(ssh(["sh", "-c", status])))
    require(
        current["backend"] == "Running"
        and current["tags"] == [cfg.tag]
        and current["node_id"]
        and service._confirm_owned(current["node_id"], host, cfg.tag),
        "Unverified guest tailnet device.",
    )
    local(manager, worker, row)
    record.update(node_sha=tw.sha(current["node_id"]), device_ref=current["node_id"], delivery="confirmed")
    manager._store(worker, row)
    ssh(["sync"])
    return "joined"


def ssh_target(manager, member):
    """Resolve the enrolled guest via the local tailnet inventory for this session."""
    import ipaddress

    record = member.get("guest_node") or {}
    service = workers(manager, member)
    name = member["uml_identity"]["name"]
    device = record.get("device_ref")
    require(
        isinstance(device, str)
        and device
        and tw.sha(device) == record.get("node_sha")
        and tw.sha(name) == record.get("host_sha"),
        "Enrolled guest identity changed.",
    )
    peer = service.pc.peer(record["node_sha"])
    if peer is None:
        raise ConnectionError("Enrolled peer is absent from the local tailnet.")
    require(
        peer.get("ID") == device and peer.get("HostName") == name and peer.get("Tags") == [record["tag"]],
        "Enrolled peer identity changed.",
    )
    if peer.get("Online") is False:
        raise ConnectionError("Enrolled peer is offline.")
    require(peer.get("Online") is True, "Enrolled peer status unverified.")
    address = ipaddress.IPv4Address(tw.peer_addr(peer))
    require(address in ipaddress.ip_network("100.64.0.0/10"), "Invalid enrolled guest address.")
    return str(address)


def certified(member):
    """The last admission took a login over the tailnet, and the guest still is this device."""
    found = (member.get("routes") or {}).get("tailnet") or {}
    return bool(found.get("ok") and (member.get("guest_node") or {}).get("node_sha"))


SSH_PORT = 2222  # Where the node of the guest passes connections on to its SSH server.
WIRE_OPEN_S = 10


class Wire:
    """The bytes of the guest's SSH server over the tailnet of this PC, with the calls of PortalSocket. It is open once
    that server has spoken: SSH servers speak first. OpenSSH then checks the pinned host key as on every way."""

    lost = None

    def __init__(self, address):
        self.sock, self.first = socket.create_connection((address, SSH_PORT), timeout=WIRE_OPEN_S), b""
        try:
            while len(self.first) < 4 and (part := self.sock.recv(CHUNK)):
                self.first += part
            if not self.first.startswith(b"SSH-"):
                raise ConnectionError("No SSH server answers at the tailnet address of the guest.")
            self.sock.settimeout(None)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            # A dead network ends the connection after two minutes, as on the platform route.
            for name, value in (("TCP_KEEPIDLE", 15), ("TCP_KEEPINTVL", 15), ("TCP_KEEPCNT", 8)):
                with suppress(AttributeError, OSError):
                    self.sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)
        except BaseException:
            self.sock.close()
            raise

    def recv(self):
        data, self.first = self.first, b""
        try:
            data = data or self.sock.recv(CHUNK)
        except OSError:
            self.lost = "the connection over the tailnet broke"
        if not data:
            raise ConnectionClosedError(None, None)  # What `pump` expects of a connection that has ended.
        return data

    def send(self, data):
        self.sock.sendall(data)

    def close(self):
        """No more input."""
        with suppress(OSError):
            self.sock.shutdown(socket.SHUT_WR)

    def abandon(self):
        with suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)

    def stop(self):
        self.abandon()
        self.sock.close()


def prepare_route(manager, worker, row, route):
    from .compute_admission import remote

    # Forward only on the enrolled tailnet, to the same guest sshd and the same client and host pins.
    remote(
        manager,
        worker,
        row,
        route,
        ["sh", "-c", 'exec "$HOME/.dtn/bin/tailscale" serve --bg --tcp=$1 tcp://127.0.0.1:22', "_", str(SSH_PORT)],
    )


def retire(manager, worker, row, *, terminal=False):
    member = row["compute"]
    record = member.get("guest_node")
    if not record:
        return
    device = record.get("device_ref")
    if record.get("verified_gone"):
        if isinstance(device, str) and device and tw.sha(device) == record.get("node_sha"):
            return
        # Older clients also wrote this receipt after an empty hostname search.
        local(manager, worker, row, retiring=True)
        record.pop("verified_gone")
        manager._store(worker, row)
    local(manager, worker, row, retiring=True)
    if record.get("delivery") == "not_dispatched" and not (device or record.get("node_sha")):
        # No key was sent. Retirement needs no device operation or absence receipt.
        return
    service = workers(manager, member)
    service.require_api()
    api = service.api
    if not record.get("node_sha"):
        marker = record.get("enrollment_id")
        if marker:
            owned = owned_devices(api, record)
            if (
                not owned
                and record.get("guarded_handoff") is True
                and record.get("delivery") == "pending"
                and not terminal
            ):
                from .compute_guest import direct

                # A claimed handoff cannot be cancelled, even when inventory is empty.
                # A missing guest journal is equally inconclusive.
                answer = direct(manager, row, ["python3", "-IB", "-c", HANDOFF, "cancel", marker])
                require(
                    answer.get("exit_code") == 0 and answer.get("stdout", "").strip() == marker + " cancel",
                    "Guest enrollment handoff could not be cancelled.",
                )
                kid = record.get("key_id")
                require(kid and api.revoke_key(kid) in (200, 204, 404), "Guest enrollment key revocation unconfirmed.")
                local(manager, worker, row, retiring=True)
                record["delivery"] = "not_dispatched"
                manager._store(worker, row)
                return
            require(len(owned) == 1, "Guest enrollment attribute unconfirmed.")
            device = owned[0]
        elif record.get("delivery") == "pending" and record.get("persistent") is False and not terminal:
            # The unmarked ephemeral request can recover its ID from the owned guest.
            from .compute_guest import direct

            reply = direct(manager, row, ["sh", "-c", '"$HOME/.dtn/bin/tailscale" status --json'])
            require(reply.get("exit_code") == 0, "Unsettled guest enrollment. Verify the original node id.")
            facts = tw._self_facts(json.loads(reply["stdout"]))
            device = facts["node_id"]
            require(
                device
                and facts["tags"] == [record["tag"]]
                and any(tw._device_id(d) == device for d in api.tagged_devices(record["tag"])),
                "Guest node identity unconfirmed.",
            )
        else:
            require(False, "Unattributed guest enrollment requires a device receipt.")
        record.update(node_sha=tw.sha(device), device_ref=device)
        manager._store(worker, row)
    require(
        isinstance(device, str) and device and tw.sha(device) == record["node_sha"], "Guest device reference changed."
    )
    receipt = service._delete_node(record)
    require(
        receipt.get("verified_gone") is True and service.api.device_status(device) == 404,
        "Guest device removal unverified.",
    )
    local(manager, worker, row, retiring=True)
    record["verified_gone"] = True
    manager._store(worker, row)
