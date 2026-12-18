"""Provision and connect to a lease-owned daemon using its independently observed host identity."""

import json
import os
import re
import secrets
import shlex
import subprocess

from . import compute_keys, compute_transport
from .compute_draft import access, field, local, require
from .compute_portal import lease_token
from .errors import BridgeError

# The platform's own sshd listens on 0.0.0.0:22 and [::]:22 with no authentication (MEASURED 2026-12-18) and is
# never a target. Gate on the lease daemon instead: the recorded listener must be the lease's own sshd process
# (same PID start time, started with the lease config) and must listen on loopback only, never on port 22.
LEASE_LISTENER = """
import ipaddress,json,os,socket,sys
from pathlib import Path
lease=Path.home()/".local/state/dot-bridge-cloud-worker/leases"/sys.argv[1]
root=Path(sys.argv[2] if len(sys.argv)>2 else "/proc")
record=json.loads((lease/"listener.json").read_text())
port,pid=int(record["port"]),int(record["pid"])
proc=root/str(pid)
# sshd retitles itself ("sshd: /usr/sbin/sshd -f CONFIG [listener]"), so read the text, and the exe link.
title=(proc/"cmdline").read_bytes().replace(bytes(1),b" ").strip()
birth=(proc/"stat").read_text().rsplit(")",1)[1].split()[19]
config=str(lease/"sshd_config").encode()
link=proc/"exe"
# procfs always has a symlink here; a regular file only exists in the offline fixture tree.
exe=os.readlink(link) if link.is_symlink() else (link.read_text().strip() if link.is_file() else "")
started=any(title.startswith(p+b"/usr/sbin/sshd -f "+config+b" ") or title==p+b"/usr/sbin/sshd -f "+config
            for p in (b"",b"sshd: "))
daemon=(proc/"comm").read_text().strip()=="sshd" and exe=="/usr/sbin/sshd" and started
daemon=daemon and birth==record["birth"]
lease_listeners=[]
platform=[]
for family,table in ((socket.AF_INET,"tcp"),(socket.AF_INET6,"tcp6")):
    path=root/"net"/table
    if not path.exists(): continue
    for line in path.read_text().splitlines()[1:]:
        fields=line.split()
        addr,hexport=fields[1].split(":")
        if fields[3]!="0A": continue
        data=bytes.fromhex(addr)
        if sys.byteorder=="little":
            data=b"".join(data[i:i+4][::-1] for i in range(0,len(data),4))
        loopback=ipaddress.ip_address(socket.inet_ntop(family,data)).is_loopback
        if int(hexport,16)==port: lease_listeners.append(loopback)
        if int(hexport,16)==22: platform.append(loopback)
print(json.dumps(dict(port=port,daemon=daemon,lease_loopback_only=bool(lease_listeners) and all(lease_listeners),
                      platform_port22_wildcard=bool(platform) and not all(platform))))
"""
LEASE_DIR = ".local/state/dot-bridge-cloud-worker/leases"
START = 'exec /usr/bin/python3 -IB "$HOME/.local/share/dot-bridge-cloud-worker/lease-sshd.py" "$1" "$2"'
HOST = 'exec /usr/bin/ssh-keygen -lf "$HOME/.local/state/dot-bridge-cloud-worker/leases/$1/host.pub" -E sha256'
RELAY = """
set -eu
dir="$HOME/.local/state/dot-bridge-cloud-worker/leases/$1"
test -d "$dir"
umask 077
DBRELAY_LEASE_TOKEN=$(cat "$dir/portal-token")
export DBRELAY_LEASE_TOKEN
setsid -f "$HOME/.local/bin/dbrelay" ws-serve -origin "$2" -lease "$1" </dev/null >"$dir/portal.log" 2>&1
# Return only once the relay accepts connections on its portal port.
exec /usr/bin/python3 -IB -c "
import socket,time
for _ in range(100):
    try:
        socket.create_connection((\"127.0.0.1\",8080),0.2).close(); raise SystemExit(0)
    except OSError: time.sleep(0.1)
raise SystemExit(1)"
"""


def shell(manager, row, argv):
    res = manager.service.execute(row["environment_id"], argv, cwd="/tmp", output_bytes_cap=8192, timeout_ms=45_000)
    require(res.get("exit_code") == 0, "Lease guest operation refused.")
    return res["stdout"].strip()


def isolation(manager, row):
    """The lease daemon is the recorded, loopback-only, non-22 listener. Returns the observation."""
    worker = row["compute"]["generation"]
    seen = json.loads(shell(manager, row, ["/usr/bin/python3", "-IB", "-c", LEASE_LISTENER, worker]))
    expected = (row["compute"].get("ssh") or {}).get("port", seen.get("port"))
    require(
        seen.get("daemon") is True
        and seen.get("lease_loopback_only") is True
        and type(seen.get("port")) is int
        and seen["port"] != 22
        and seen["port"] == expected,
        "Lease SSH listener isolation is unverified.",
    )
    return seen


def origin(manager, row):
    response = manager.asb.unary(
        "EnvironmentService/ListPortals", {"environment_id": row["environment_id"]}, timeout=20
    )
    portals = field(field(response, "portals"), "values")
    require(isinstance(portals, list), "Incomplete portal inventory.")
    matches = [p for p in portals if field(p, "container_port") in (8080, "8080")]
    require(len(matches) == 1, "Expected one lease HTTP portal.")
    portal = matches[0]
    url = field(portal, "url")
    require(
        field(portal, "protocol") == "PORTAL_PROTOCOL_HTTP"
        and field(field(portal, "access"), "scope") == "PORTAL_SCOPE_OWNER"
        and isinstance(url, str)
        and re.fullmatch(r"https://[a-z0-9-]+\.chatgpt\.site/?", url),
        "Expected a private owner portal.",
    )
    return url.rstrip("/")


def setup(manager, worker, row):
    platform_key = access(manager, worker, row)
    public = compute_keys.identity(manager.home, worker)
    receipt = json.loads(shell(manager, row, ["sh", "-c", START, "_", worker, public]))
    host = receipt["host_key"]
    host_pin = compute_keys.fingerprint(host)
    require(
        receipt.get("handle") == worker and receipt.get("fingerprint") == host_pin != platform_key,
        "Lease daemon identity conflicts with platform SSH.",
    )
    verified = shell(manager, row, ["sh", "-c", HOST, "_", worker]).split()
    require(len(verified) >= 2 and verified[1] == host_pin, "Independent lease host-key check failed.")
    port = receipt.get("port")
    require(type(port) is int and 1024 <= port <= 65535, "Invalid lease daemon port.")
    seen = isolation(manager, {**row, "compute": {**row["compute"], "ssh": {"port": port}}})
    # The lease daemon starts sessions with a clean environment, and the attested ~/.profile and ~/.bashrc
    # must not change. Keep the guest proxy settings in the lease's own state directory instead; every
    # compute ssh command sources it (see remote_command).
    from .tailnet_worker import PROXY_SHELL

    home = shell(manager, row, ["sh", "-c", 'printf %s "$HOME"'])
    require(re.fullmatch(r"/[A-Za-z0-9_/-]+", home) and ".." not in home, "Invalid guest home.")
    manager.service.write_file(row["environment_id"], f"{home}/{LEASE_DIR}/{worker}/proxy.sh", PROXY_SHELL.encode())
    local(manager, worker, row)
    compute_keys.pin(manager.home, worker, worker, host)
    observed = {"port": port, "host_key": host, "client_pin": compute_keys.fingerprint(public)}
    row["compute"]["platform_port22_wildcard"] = seen.get("platform_port22_wildcard")
    previous = row["compute"].get("ssh")
    require(previous is None or all(previous.get(k) == v for k, v in observed.items()), "Lease SSH identity changed.")
    row["compute"]["ssh"] = {**(previous or {}), **observed}
    manager._store(worker, row)


def start_portal(manager, worker, row):
    url = origin(manager, row)
    isolation(manager, row)
    local(manager, worker, row)
    with compute_keys.directory(manager.home, worker) as directory:
        try:
            with os.fdopen(directory.open_file("portal-token"), "r", encoding="ascii") as stream:
                token = stream.read(65)
        except FileNotFoundError:
            token = lease_token()
            with directory.stage("portal-token", token.encode(), overwrite=False) as (publish, _):
                publish()
    require(re.fullmatch("[0-9a-f]{64}", token), "Invalid lease token.")
    env = row["environment_id"]
    remote_home = shell(manager, row, ["sh", "-c", 'printf %s "$HOME"'])
    require(re.fullmatch(r"/[A-Za-z0-9_/-]+", remote_home) and ".." not in remote_home, "Invalid guest home.")
    manager.service.write_file(
        env, remote_home + "/.local/state/dot-bridge-cloud-worker/leases/" + worker + "/portal-token", token.encode()
    )
    compute_transport.port_number(row)
    shell(manager, row, ["sh", "-c", RELAY, "_", worker, url])
    local(manager, worker, row)
    row["compute"]["ssh"]["origin"] = url
    manager._store(worker, row)


def proxy_argv(home, worker):
    """The ProxyCommand OpenSSH runs: this interpreter and package, the same profile, one lease."""
    import sys

    return [sys.executable, "-I", "-m", "dot_bridge", "--codex-home", str(home.resolve()), "compute", "proxy", worker]


def proxy_command(argv):
    text = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    require(not any(ord(c) < 32 for c in text), "Invalid ProxyCommand path.")
    return text.replace("%", "%%")


def portal_token(directory):
    with os.fdopen(directory.open_file("portal-token"), "r", encoding="ascii") as stream:
        token = stream.read(65)
    require(re.fullmatch("[a-f0-9]{64}", token), "Invalid portal token.")
    return token


def proxy(manager, worker):
    """Body of `compute proxy HANDLE`: bridge this process's stdio to the lease relay over the portal."""
    row = manager.record(worker)
    require(row and row.get("state") == "running", "Compute lease is unavailable.")
    local(manager, worker, row)
    member = row["compute"]
    require(member.get("admission") in ("observed", "certifying"), "Lease admission incomplete.")
    info = member.get("ssh") or {}
    require(isinstance(info.get("origin"), str), "Lease portal is not started.")
    with compute_keys.directory(manager.home, worker) as directory:
        token = portal_token(directory)
    ws = compute_transport.portal_socket(manager.asb, info["origin"], token)
    compute_transport.pump(ws, *compute_transport.stdio())


def ssh(manager, worker, row, route, command, *, tty=False, identity=None, **kwargs):
    """Run one fresh OpenSSH process. Caller verifies admission and handles a failed preflight separately."""
    require(route in compute_transport.ROUTES, "Unverified compute SSH route.")
    if route not in compute_transport.ENABLED:
        raise BridgeError(
            "This compute route is not available in this release.",
            code="route_not_enabled",
            details={"reason": "route_not_enabled", "route": route},
        )
    info = row["compute"]["ssh"]
    with compute_keys.directory(manager.home, worker) as directory:
        known = compute_keys.read_pins(directory)
        require(known.get(worker) == info["host_key"], "Local SSH pin differs from lease.")
        hosts = (directory.path / "known_hosts").as_posix()
        client = directory.path / "client"
    require('"' not in hosts and not any(ord(c) < 32 for c in hosts), "Invalid SSH pin path.")
    options = [
        "ProxyCommand=" + proxy_command(proxy_argv(manager.home, worker)),
        "StrictHostKeyChecking=yes",
        'UserKnownHostsFile="' + hosts.replace("%", "%%") + '"',
        "GlobalKnownHostsFile=none",
        "HostKeyAlias=" + worker,
        "CheckHostIP=no",
        "IdentityAgent=none",
        "IdentitiesOnly=yes",
        "PreferredAuthentications=publickey",
        "BatchMode=yes",
        "PasswordAuthentication=no",
        "KbdInteractiveAuthentication=no",
        "ConnectTimeout=30",
        "ServerAliveInterval=20",
        "ClearAllForwardings=yes",
        "ControlMaster=no",
        "ControlPath=none",
        "UpdateHostKeys=no",
        "LogLevel=ERROR",
    ]
    argv = [compute_keys.binary("ssh"), "-F", "none", "-tt" if tty else "-T"]
    for option in options:
        argv.extend(["-o", option])
    argv.extend(["-i", str(identity or client), "agent@" + worker, remote_command(worker, command)])
    return subprocess.run(argv, **kwargs)


def remote_command(worker, command):
    """Source the lease proxy settings, then run the command, or a login shell when there is none."""
    setup = f'. "$HOME/{LEASE_DIR}/{worker}/proxy.sh" 2>/dev/null || :; '
    return setup + (shlex.join(command) if command else 'exec "${SHELL:-/bin/bash}" -l')


def transfer_probe(manager, worker, row, route):
    """Upload through a fresh SSH process, then download through another."""
    import hashlib

    payload = secrets.token_bytes(256 * 1024)
    path = "/tmp/db-probe-" + secrets.token_hex(16)
    try:
        put = ssh(
            manager,
            worker,
            row,
            route,
            ["sh", "-c", 'umask 077; set -C; cat > "$1" && sha256sum "$1"', "_", path],
            input=payload,
            capture_output=True,
            timeout=90,
        )
        require(
            put.returncode == 0 and put.stdout.split()[:1] == [hashlib.sha256(payload).hexdigest().encode()],
            "SSH upload verification failed.",
        )
        get = ssh(manager, worker, row, route, ["cat", path], capture_output=True, timeout=90)
        require(get.returncode == 0 and get.stdout == payload, "SSH download verification failed.")
    finally:
        shell(manager, row, ["rm", "-f", "--", path])
