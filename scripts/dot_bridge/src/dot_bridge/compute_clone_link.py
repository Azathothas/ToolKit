# SPDX-License-Identifier: 0BSD
"""Temporary, pinned SSH paths between leases. Each helper lives for one control login."""

from contextlib import ExitStack
import base64
import getpass
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading

if not __package__:
    relay_copy = globals().get("relay_copy")


def private(path, data):
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as stream:
        stream.write(data)


def key(value):
    if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]+=*", value):
        raise ValueError("Invalid public key.")
    base64.b64decode(value.split()[1], validate=True)
    return value


def local_address():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect(("192.0.2.1", 9))
        return sock.getsockname()[0]


def configure(folder, target, hop, router, *, source=None):
    blocks, pins = [], []
    aliases = {}
    direct = not target.get("guest") and target["address"] != source

    def block(label, peer, names):
        address = str(ipaddress.IPv4Address(peer["address"]))
        port, user = peer["port"], peer["user"]
        if type(port) != int or not 0 < port < 65536 or not re.fullmatch("[a-z_][a-z0-9_-]*", user):
            raise ValueError("Invalid endpoint.")
        pins.append(f"{label} {key(peer['host'])}")
        pair = next(iter(peer.get("pairs", [])), peer.get("pair"))
        if pair and router:
            if not re.fullmatch("[a-zA-Z0-9-]{1,100}", pair["name"]):
                raise ValueError("Invalid relay pair.")
            token = folder / (names[0] + ".token" if names[0].startswith("relay-") else label + ".token")
            private(token, pair["token"])
            proxy = shlex.join(
                [str(router), "relay", "connect", pair["name"], "--token-file", str(token), "--resume", "-q"]
            )
        else:
            proxy = None
        for name in names:
            if name == "relay" and not proxy or name == "tailnet" and not peer.get("tailnet"):
                continue
            addr = str(ipaddress.IPv4Address(peer["tailnet"])) if name == "tailnet" else address
            blocks.extend(
                [f"Host {name}", f" HostName {addr}", f" Port {port}", f" User {user}", f" HostKeyAlias {label}"]
            )
            if name == "tailnet" and (cli := Path.home() / ".dtn/bin/tailscale").is_file():
                blocks.append(" ProxyCommand " + shlex.join([str(cli), "nc", addr, str(port)]))
            if proxy and (name.startswith("relay") or name == "hop"):
                blocks.append(" ProxyCommand " + proxy)
            if label == "target":
                if name != "direct" or direct:
                    aliases[name] = name

    block("target", target, ("direct", "tailnet", "relay") if direct or hop else ("tailnet", "relay"))
    if router:
        for i, pair in enumerate(target.get("pairs", [])[1:], 1):
            block("target", dict(target, pairs=[pair]), (f"relay-{i}",))
    if hop:
        block("hop", hop, ("hop",))
    private(folder / "known", "\n".join(pins) + "\n")
    blocks.extend(
        [
            "Host *",
            f' IdentityFile "{folder}/client"',
            f' UserKnownHostsFile "{folder}/known"',
            " IdentitiesOnly yes",
            " IdentityAgent none",
            " GlobalKnownHostsFile none",
            " BatchMode yes",
            " StrictHostKeyChecking yes",
            " ControlMaster no",
            " ControlPath none",
            " ForwardAgent no",
        ]
    )
    config = folder / "config"
    private(config, "\n".join(blocks) + "\n")
    return config, aliases, "hop" if hop else None


def binary(folder, pin):
    if not re.fullmatch("[0-9a-f]{64}", pin["sha256"]):
        raise ValueError("Invalid router pin.")
    cached = Path.home() / ".cache/dot-bridge" / ("podnet-" + pin["sha256"])
    for source in (cached, *pin["sources"]):
        target = folder / "router"
        if isinstance(source, Path):
            if not source.is_file():
                continue
            shutil.copyfile(source, target)
        else:
            if not shutil.which("curl"):
                return None
            reply = subprocess.run(
                [
                    "curl",
                    "-fsSL",
                    "--proto",
                    "=https",
                    "--proto-redir",
                    "=https",
                    "--max-time",
                    "150",
                    "-o",
                    str(target),
                    "--",
                    source,
                ],
                capture_output=True,
            )
            if reply.returncode:
                continue
        with target.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() == pin["sha256"]:
                target.chmod(0o700)
                return target
    return None


def new_key(path):
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-C", "", "-N", "", "-f", str(path)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
    )
    return key(path.with_suffix(".pub").read_text().strip())


def emit(data):
    print(json.dumps(data), flush=True)


def message():
    return json.loads(sys.stdin.buffer.readline(1 << 20))


def serve_tailnet(stack, device, port):
    if not device:
        return None
    cli = str(Path.home() / ".dtn/bin/tailscale")
    quiet = dict(capture_output=True, stdin=subprocess.DEVNULL, timeout=30)
    try:
        status = subprocess.run([cli, "status", "--json", "--peers=false"], **quiet)
        if status.returncode:
            return None
        me = json.loads(status.stdout)["Self"]
        if me["ID"] != device:
            raise ValueError("The destination enrollment changed.")
        address = next((v for v in me["TailscaleIPs"] if ipaddress.ip_address(v).version == 4), None)
        if not address:
            return None
        existing = subprocess.run([cli, "serve", "status", "--json"], **quiet)
        if existing.returncode or str(port) in (json.loads(existing.stdout) or {}).get("TCP", {}):
            return None
        # A foreground serve belongs to this control login and is removed when the CLI disconnects.
        child = subprocess.Popen(
            [cli, "serve", f"--tcp={port}", f"tcp://127.0.0.1:{port}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        stack.callback(child.wait)
        stack.callback(child.terminate)
        return address
    except (OSError, subprocess.TimeoutExpired):
        return None


def node(folder, stack, request, router):
    host = new_key(folder / "host")
    public = key(request["public"])
    forward = request.get("forward")
    allow = "no"
    options = "restrict"
    if forward:
        target = str(ipaddress.IPv4Address(forward["address"]))
        port = int(forward["port"])
        if not 0 < port < 65536:
            raise ValueError("Invalid jump target.")
        allow = "local"
        options += f',port-forwarding,permitopen="{target}:{port}",command="/bin/false"'
    private(folder / "authorized", f"{options} {public}\n")
    conf = folder / "sshd_config"
    private(
        conf,
        f'HostKey "{folder}/host"\nAuthorizedKeysFile "{folder}/authorized"\nUsePAM no\n'
        "AuthenticationMethods publickey\nPasswordAuthentication no\nKbdInteractiveAuthentication no\n"
        f"AllowTcpForwarding {allow}\nAllowStreamLocalForwarding no\nAllowAgentForwarding no\nX11Forwarding no\n"
        "PermitTunnel no\nPermitUserRC no\nPermitUserEnvironment no\n",
    )

    class Server(socketserver.ThreadingTCPServer):
        daemon_threads = True
        request_queue_size = 64

    class Login(socketserver.BaseRequestHandler):
        def handle(self):
            subprocess.run(
                ["/usr/sbin/sshd", "-i", "-f", str(conf)],
                stdin=self.request,
                stdout=self.request,
                stderr=subprocess.DEVNULL,
            )

    server = stack.enter_context(Server(("", 0), Login))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    stack.callback(server.shutdown)
    port = server.server_address[1]
    address = local_address()
    pairs = []
    if router:
        if __package__:
            from . import relay_copy as relay
        else:
            relay = relay_copy
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="clone-relay-")))
        stack.callback(relay.tidy, router, directory)
        try:
            door, ready = relay.nodes(router, directory, 1 if forward else relay.MOST // relay.SHARE)
        except relay.Unreached:
            pass
        else:
            pairs = [dict(name=p["name"], token=p["token"]) for p in ready]

            class RelayServer(socketserver.ThreadingUnixStreamServer):
                daemon_threads = True

            listener = stack.enter_context(RelayServer(None, Login, bind_and_activate=False))
            listener.socket.close()
            listener.socket = door
            threading.Thread(target=listener.serve_forever, daemon=True).start()
            stack.callback(listener.shutdown)
    emit(
        dict(
            host=host,
            address=address,
            user=getpass.getuser(),
            port=port,
            pairs=pairs,
            tailnet=serve_tailnet(stack, request.get("device"), port),
        )
    )


def main():
    import signal

    def disconnected(number, _frame):
        raise SystemExit(128 + number)

    for number in (signal.SIGTERM, getattr(signal, "SIGHUP", None)):
        if number is not None:
            signal.signal(number, disconnected)
    os.umask(0o077)
    request = message()
    # StrictModes checks the ancestors of AuthorizedKeysFile. A private directory below a shared /tmp is insufficient.
    base = Path.home() / ".cache/dot-bridge-clone"
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = base.lstat()
    if (
        base.is_symlink()
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
        or any(c in str(base) for c in ('"', "%", "\\", "\n", "\r"))
    ):
        raise ValueError("Unsafe private transfer directory.")
    with tempfile.TemporaryDirectory(prefix="login-", dir=base) as scratch, ExitStack() as stack:
        folder = Path(scratch)
        if request["role"] == "source":
            emit(new_key(folder / "client"))
            router = binary(folder, request["pin"])
            peers = message()
            config, aliases, jump = configure(folder, peers["target"], peers.get("hop"), router, source=local_address())
            emit(dict(config=str(config), aliases=aliases, jump=jump))
        else:
            node(folder, stack, request, binary(folder, request["pin"]))
        sys.stdin.buffer.read(1)


if __name__ == "__main__":
    main()
