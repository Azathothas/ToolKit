"""Offline guard for dot_bridge tests: fail loudly on any non-loopback network call.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Any

LOOPBACK_NAMES = {None, "", "localhost", "localhost.localdomain", "ip6-localhost"}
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

    return {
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
