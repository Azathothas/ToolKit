#!/usr/bin/python3 -I
"""The guest kit's passt-compatible L2 launcher. All configuration is data."""

import argparse
import hashlib
import ipaddress
import json
import os
import re
import socket
import stat
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit


def private_directory(path):
    if path.resolve(strict=True) != path or not path.is_dir() or path.stat().st_uid != os.getuid():
        raise ValueError("invalid lease directory")
    if path.stat().st_mode & 0o022:
        raise ValueError("lease directory is writable by another user")


def atomic_data(directory, name, data):
    private_directory(directory)
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
        stage = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.seek(0)
            if tmp.read() != data:
                raise OSError("guest file verification failed")
        except BaseException:
            stage.unlink(missing_ok=True)
            raise
    try:
        if stage.is_symlink():
            raise OSError("guest file verification failed")
        os.replace(stage, directory / name)
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        stage.unlink(missing_ok=True)


def proxy_settings(proxy):
    parsed = urlsplit(proxy)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.path not in {"", "/"}
        or parsed.fragment
        or parsed.query
        or any(ord(c) < 33 or ord(c) == 127 for c in proxy)
    ):
        raise ValueError("invalid proxy endpoint")
    if parsed.port == 0:
        raise ValueError("invalid proxy port")
    return {"https_proxy": proxy}


# `warp`: guest TCP, UDP and DNS go end to end through WARP (MASQUE, or podnet's relay failover behind a
# TLS-intercepting proxy), so guests see public WebPKI certificates. `out`: the host's HTTPS proxy.
VIAS = ("warp", "out")


def save_settings(directory, proxy, via="out", *, fallback=True):
    if via not in VIAS:
        raise ValueError("invalid podnet route")
    atomic_data(
        directory,
        "podnet-net.env",
        json.dumps({**proxy_settings(proxy), "via": via, **({} if fallback else {"fallback": False})}).encode(),
    )


# The platform's proxy refuses what tailscaled needs, so under `out` its names go through a WARP session. tailscaled
# calls DERP servers and peers by address, not by name, so every real address goes that way too. The guest's DNS gives
# each name an address of 198.18.0.0/15, so everything that programs reach by name keeps the way of `out` (#153).
TAILSCALE_RULES = """domain:tailscale.com=warp
domain:.tailscale.com=warp
cidr:198.18.0.0/15=out
cidr:0.0.0.0/0=warp
"""
# In the container the platform runs an SSH server on port 22 of every address, and it asks for no key. So a guest must
# not reach an address of its container. Every router build closes these ranges for a guest by itself, before any rule
# (podnet's default blocks, passt's --fence). An address of the container outside of them gets a rule of its own.
CLOSED = tuple(
    map(
        ipaddress.ip_network,
        ("0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12")
        + ("192.0.0.0/24", "192.168.0.0/16", "224.0.0.0/3"),
    )
)
READY, WAIT, TRIAL = "podnet-ready.json", "podnet-wait", "podnet-trial"
START_S = 60
# The builds before `optional:`, `tailscale:` and `user_rules:`. Any other pin (PIN_PODNET in pins.env, podnet= in
# vm/kit.pin) gets the route file with these keys, and TRIAL and TAILSCALE_RULES are not used any more. When these
# builds are gone from pins.env, delete them here, and with them everything that `layered` leaves out.
TRIAL_BUILDS = ("b59eb44580ea", "952bd393d39a")  # The first digits. The whole digest is checked against pins.env.
USER_RULES = b"""# Your own rules of this guest's network, one in each line. They come before the rules of the bridge.
# A change counts within seconds. Example, for Cloudflare Mesh inside the guest: cidr:162.159.192.0/20=out
"""
# Whether the guest was asked to join a tailnet. Only then does its router open a WARP session.
ASKED = "tailnet-asked"
# The direct road into the tailnet: the service's own node beside this container, an HTTP proxy for TCP only. The
# file has the end of the tailnet's names. By name only: the router closes 100.64.0.0/10 before it reads a rule, and it
# opens that net only together with every private one, also with the addresses of this container.
ROAD, NODE = "tailnet-road", ("proxy", 8088)


def open_addresses(trie=Path("/proc/net/fib_trie")):
    """The addresses of this container that no router closes by itself. Usually there are none."""
    own = set(re.findall(r"\|-- (\S+)\n\s+/32 host LOCAL", trie.read_text()))
    return sorted(ip for ip in own if not any(ipaddress.ip_address(ip) in net for net in CLOSED))


def is_layered(digest):
    """Does this build know the route file with `optional:`, `tailscale:` and `user_rules:`?"""
    return not digest.startswith(TRIAL_BUILDS)


def tailnet_asked(folder):
    """A guest of the time before this file existed keeps its way for Tailscale."""
    try:
        return (folder / ASKED).read_bytes() != b"no"
    except FileNotFoundError:
        return True


def ask_tailnet(folder, answer):
    """Note what the bridge says now: joined or about to join, or not. True: the router has to start again for it."""
    before = tailnet_asked(folder)
    if not (folder / ASKED).exists() or before != (answer == "yes"):
        atomic_data(folder, ASKED, answer.encode())
    return before != (answer == "yes")


def road(folder, address=NODE, tries=5):
    """(the node as a network of the router, its rule), or (None, ""). Without a node nothing listens there."""
    try:
        suffix = (folder / ROAD).read_text()
    except FileNotFoundError:
        return None, ""
    if not re.fullmatch(r"[a-z0-9.-]+\.ts\.net", suffix):
        return None, ""
    for attempt in range(tries):
        time.sleep(attempt and 1)
        try:
            host, port = socket.getaddrinfo(*address, socket.AF_INET, socket.SOCK_STREAM)[0][4]
            socket.create_connection((host, port), timeout=2).close()
        except OSError:
            continue
        return f"http://{host}:{port}", f"domain:.{suffix}=road\n"
    return None, ""


def route(
    argv,
    run,
    via="out",
    state=None,
    *,
    fallback=True,
    tailscale=False,
    previous=False,
    layered=False,
    closed=(),
    node=None,
):
    """The route file. `previous` leaves out what the first build, 952bd393, does not know; `layered` uses what
    only the builds after TRIAL_BUILDS know. The state folder of this guest is kept on its disk. `closed`: addresses
    that route.rules closes. `node`: the direct road into the tailnet."""
    parser = argparse.ArgumentParser(allow_abbrev=False)
    for option in ("-f", "--seqpacket", "--no-namespaces", "--fence", "-4", "--no-map-gw", "--no-dhcp", "-q"):
        parser.add_argument(option, action="store_true")
    for option in ("-s", "-a", "-n", "-g", "--dns-forward", "-m", "-t", "-u"):
        parser.add_argument(option, required=True)
    args = parser.parse_args(argv)
    if (
        Path(args.s) != run / "net.sock"
        or args.t != "127.0.0.1/2022:22"
        or args.u != "41641"
        or args.dns_forward != args.g
        or not args.fence
    ):
        raise ValueError("unexpected guest socket, publish address or fence")
    subnet = ipaddress.IPv4Network(f"{args.a}/{args.n}", strict=False)
    if subnet != ipaddress.IPv4Network("192.168.127.0/24") or args.a != "192.168.127.2" or args.g != "192.168.127.1":
        raise ValueError("unexpected guest subnet")
    mtu = int(args.m)
    if not 576 <= mtu <= 65535:
        raise ValueError("invalid guest MTU")
    if via not in VIAS or state is None or tailscale and via != "out":
        raise ValueError("invalid podnet route")
    guest = dict(
        wire=f"unix-eth:{args.s}",
        name="vm",
        net=str(subnet),
        via=via,
        mtu=mtu,
        dns="fake",
        egress="open",
        publish=[f"127.0.0.1:2022={args.a}:22"],
    )
    if not previous:
        # Direct paths of a tailscaled in the guest. Only this container reaches the port.
        guest["publish"].append(f"udp:127.0.0.1:41641={args.a}:41641")
    if mtu > 9000:
        guest["tcp_buffer"] = 1048576
    networks, extra = {"out": "process"}, {}
    if tailscale:
        networks["warp"] = "warp"
        if layered:
            guest["tailscale"] = "warp"
            extra["optional"] = {"warp": "out"}  # The router is ready at once. WARP joins later, and may fail.
    elif via == "warp":
        if not fallback:
            networks.clear()
        networks = {"warp": "warp" if previous else "warp:lanes=4", **networks}
    if node:
        networks["road"] = node
    if closed or node or tailscale and not layered:
        guest["rules"] = f"{run}/route.rules"
    if layered:
        guest["user_rules"] = str(run.parent / "user.rules")
    # The state folder keeps the WARP device (warp.json) and the middlebox leg record across restarts: no new
    # registration and no repeated direct probes. Newer builds keep the names of the fake addresses there too.
    return dict(
        state_dir=str(state),
        networks=networks,
        **extra,
        control=f"unix:{run}/podnet-route.ctl",
        guests=[guest],
    )


_PLAIN = re.compile(r"[A-Za-z0-9_./][A-Za-z0-9_./:=+@-]*")


def block_yaml(data, indent=0):
    """The route file in podnet's own block form: podnet's YAML reader refuses flow collections, so JSON
    is not accepted. Only keys and plain scalars that need no quoting are written; anything else is refused."""
    pad = " " * indent
    lines = []
    for key, value in data.items():
        if not isinstance(key, str) or not _PLAIN.fullmatch(key):
            raise ValueError("unsafe podnet route key")
        if isinstance(value, dict):
            lines.append(f"{pad}{key}:")
            lines.append(block_yaml(value, indent + 2).rstrip("\n"))
        elif isinstance(value, list):
            lines.append(f"{pad}{key}:")
            for item in value:
                if isinstance(item, dict):
                    body = block_yaml(item, indent + 4).rstrip("\n").splitlines()
                    lines.append(f"{pad}  - {body[0].lstrip()}")
                    lines.extend(body[1:])
                else:
                    lines.append(f"{pad}  - {_scalar(item)}")
        else:
            lines.append(f"{pad}{key}: {_scalar(value)}")
    return "\n".join(lines) + "\n"


def _scalar(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("unsafe podnet route value")
    text = str(value)
    if not _PLAIN.fullmatch(text):
        raise ValueError("unsafe podnet route value")
    return text


def accepted(pins):
    """The router builds a lease may run: the current pin, and those before it for a snapshot that was baked earlier."""
    older = ("PIN_PODNET_PREVIOUS", "PIN_PODNET_PACKAGED_V")
    return {pins["PIN_PODNET"], *(value for name, value in pins.items() if name.startswith(older))}


def prepare(run, argv, via, *, fallback=True, previous=False, waits=True, layered=False):
    """Write the route file of this start and return the router's arguments. `waits`: the installer waits for READY.

    A router with a WARP session that does not come up ends, and the guest would have no network. TRIAL marks a start
    with the way for Tailscale; the installer removes it once the router is ready. A marker that is still there means
    that such a start failed, so this one leaves that way out and the next one tries it again. A `layered` build needs
    none of this: its WARP session is optional. The direct road is left out in the same way, in every build."""
    waits = waits and not previous
    trial = run / TRIAL
    failed = trial.exists()
    tailscale = via == "out" and waits and (layered or not failed) and tailnet_asked(run.parent)
    node, names = road(run.parent) if waits and not failed else (None, "")
    closed = open_addresses()
    # The first rule that matches wins, so the closed addresses come first.
    rules = "".join(f"cidr:{ip}/32=reject\n" for ip in closed) + names
    if layered and not (run.parent / "user.rules").exists():
        atomic_data(run.parent, "user.rules", USER_RULES)
    if tailscale and not layered:
        rules += TAILSCALE_RULES
    if node or tailscale and not layered:
        atomic_data(run, TRIAL, b"")
    else:
        trial.unlink(missing_ok=True)
    if rules:
        atomic_data(run, "route.rules", rules.encode())
    state = run / "podnet-state"
    state.mkdir(mode=0o700, exist_ok=True)
    private_directory(state)
    cfg = run / "podnet-route.yml"
    spec = route(
        argv,
        run,
        via,
        state,
        fallback=fallback,
        tailscale=tailscale,
        previous=previous,
        layered=layered,
        closed=closed,
        node=node,
    )
    atomic_data(run, cfg.name, block_yaml(spec).encode())
    if not waits:
        return ["route", "--config", str(cfg)]
    atomic_data(run, WAIT, b"")
    return ["route", "--config", str(cfg), "--ready-file", str(run / READY), "--start-timeout", str(START_S)]


def main():
    import sys

    vm = Path(__file__).resolve().parent.parent
    workspace = Path("/workspace").resolve(strict=True)
    if not vm.is_relative_to(workspace) or vm == workspace:
        raise ValueError("guest must live under /workspace")
    run = vm / "run"
    private_directory(vm)
    private_directory(run)
    settings = vm / "podnet-net.env"
    st = settings.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
        raise ValueError("unsafe podnet settings")
    saved = json.loads(settings.read_bytes())
    proxy = proxy_settings(saved["https_proxy"])["https_proxy"]
    binary = vm.parent / "in" / "podnet"
    pins = dict(
        line.split()[0].split("=", 1)
        for line in (vm.parent / "pins.env").read_text().splitlines()
        if line and not line.startswith("#")
    )
    with binary.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest not in accepted(pins):
            raise ValueError("podnet digest changed")
        options = prepare(
            run,
            sys.argv[1:],
            saved.get("via", "out"),
            fallback=saved.get("fallback", True),
            previous=digest.startswith(TRIAL_BUILDS[1]),
            # The installer of an older snapshot starts the guest a few seconds after the router, ready or not.
            waits=READY in (vm / "dot-bridge-guest").read_text(encoding="utf8"),
            layered=is_layered(digest),
        )
        os.execve(
            stream.fileno(),
            [str(binary), *options],
            {**os.environ, "HTTPS_PROXY": proxy, "https_proxy": proxy},
        )


if __name__ == "__main__":
    main()
