#!/usr/bin/python3 -I
"""The guest kit's passt-compatible L2 launcher. All configuration is data."""

import argparse
import hashlib
import ipaddress
import json
import os
import re
import stat
import tempfile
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


def save_settings(directory, proxy):
    atomic_data(directory, "podnet-net.env", json.dumps(proxy_settings(proxy)).encode())


def route(argv, run):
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
    guest = dict(
        wire=f"unix-eth:{args.s}",
        name="vm",
        net=str(subnet),
        via="out",
        mtu=mtu,
        dns="fake",
        egress="open",
        publish=[f"127.0.0.1:2022={args.a}:22"],
    )
    if mtu > 9000:
        guest["tcp_buffer"] = 1048576
    return dict(networks={"out": "process"}, control=f"unix:{run}/podnet-route.ctl", guests=[guest])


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
    proxy = proxy_settings(json.loads(settings.read_bytes())["https_proxy"])["https_proxy"]
    cfg = run / "podnet-route.yml"
    atomic_data(run, cfg.name, block_yaml(route(sys.argv[1:], run)).encode())
    binary = vm.parent / "in" / "podnet"
    pins = dict(
        line.split("=", 1)
        for line in (vm.parent / "pins.env").read_text().splitlines()
        if line and not line.startswith("#")
    )
    with binary.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != pins["PIN_PODNET"]:
            raise ValueError("podnet digest changed")
        os.execve(
            stream.fileno(),
            [str(binary), "route", "--config", str(cfg)],
            {**os.environ, "HTTPS_PROXY": proxy, "https_proxy": proxy},
        )


if __name__ == "__main__":
    main()
