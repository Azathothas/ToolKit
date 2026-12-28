"""Offline guard for dot_bridge tests: fail loudly on any non-loopback network call, on the start of a real lease
timer, which is a detached process that outlives the test run, on its registration in the user's scheduler, and on
the start of a client program that would open a real tunnel to a machine.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import ipaddress
import socket
import subprocess
from typing import Any

import process_watch

LOOPBACK_NAMES = {None, "", "localhost", "localhost.localdomain", "ip6-localhost"}
LEASE_ENTRY = "dot-bridge-leases-"
_REAL: dict[str, Any] = {}


def is_local(host: Any) -> bool:
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    if host in LOOPBACK_NAMES:
        return True
    if not isinstance(host, str):
        return False
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def _refuse(host: Any, error: type[OSError] = OSError) -> None:
    raise error(f"dot_bridge tests are offline: {host!r} is not loopback")


def _address_host(address: Any) -> Any:
    return address[0] if isinstance(address, tuple) and address else None


def replacements() -> dict[tuple[Any, str], Any]:
    if not _REAL:
        _REAL.update(
            getaddrinfo=socket.getaddrinfo,
            gethostbyname=socket.gethostbyname,
            gethostbyname_ex=socket.gethostbyname_ex,
            create_connection=socket.create_connection,
            connect=socket.socket.connect,
            connect_ex=socket.socket.connect_ex,
            popen=subprocess.Popen.__init__,
        )

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if not is_local(host):
            _refuse(host, socket.gaierror)
        return _REAL["getaddrinfo"](host, *args, **kwargs)

    def gethostbyname(host: Any) -> Any:
        if not is_local(host):
            _refuse(host, socket.gaierror)
        return _REAL["gethostbyname"](host)

    def gethostbyname_ex(host: Any) -> Any:
        if not is_local(host):
            _refuse(host, socket.gaierror)
        return _REAL["gethostbyname_ex"](host)

    def create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        if not is_local(_address_host(address)):
            _refuse(_address_host(address), ConnectionRefusedError)
        return _REAL["create_connection"](address, *args, **kwargs)

    def _inet(sock: socket.socket) -> bool:
        return sock.family in (socket.AF_INET, socket.AF_INET6)

    def connect(self: socket.socket, address: Any) -> Any:
        if _inet(self) and not is_local(_address_host(address)):
            _refuse(_address_host(address), ConnectionRefusedError)
        return _REAL["connect"](self, address)

    def connect_ex(self: socket.socket, address: Any) -> Any:
        if _inet(self) and not is_local(_address_host(address)):
            _refuse(_address_host(address), ConnectionRefusedError)
        return _REAL["connect_ex"](self, address)

    def popen(self: Any, args: Any, *rest: Any, **kwargs: Any) -> None:
        # compute_maintenance.spawn. A test that waits for its own timer process runs it without -I.
        if isinstance(args, (list, tuple)) and list(args[1:4]) == ["-I", "-m", "dot_bridge.compute_maintenance"]:
            raise RuntimeError("dot_bridge tests start no lease timer: replace compute_maintenance.spawn")
        if isinstance(args, (list, tuple)) and "dot_bridge.compute_spare" in args:
            raise RuntimeError("dot_bridge tests start no helper for connections: replace compute_spare.start")
        # compute_autostart. Its scheduler entry would stay on the PC that runs the tests.
        if isinstance(args, (list, tuple)) and any(LEASE_ENTRY in str(word) for word in args):
            raise RuntimeError("dot_bridge tests register no lease timer: replace user_scheduler.run")
        # compute_platform. The stand-ins have this word in their names.
        if isinstance(args, (list, tuple)) and "tcp-tunnel" in str(args) and "standin" not in str(args):
            raise RuntimeError("dot_bridge tests open no real tunnel: replace compute_platform.codex_candidates")
        if kwargs.get("env") is not None:
            kwargs["env"] = process_watch.carried(kwargs["env"])
        _REAL["popen"](self, args, *rest, **kwargs)

    return {
        (subprocess.Popen, "__init__"): popen,
        (socket, "getaddrinfo"): getaddrinfo,
        (socket, "gethostbyname"): gethostbyname,
        (socket, "gethostbyname_ex"): gethostbyname_ex,
        (socket, "create_connection"): create_connection,
        (socket.socket, "connect"): connect,
        (socket.socket, "connect_ex"): connect_ex,
    }


def install() -> None:
    for (owner, name), fn in replacements().items():
        setattr(owner, name, fn)
