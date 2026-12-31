# SPDX-License-Identifier: 0BSD
"""Fixed-port listener ownership checks shared by HTTP and WebSocket servers."""

import errno
import ipaddress
import socket
import subprocess
import sys
from contextlib import contextmanager

import psutil

from .windows_console import NO_WINDOW
from .errors import BridgeError


def _windows_listeners(port):
    try:
        return [
            (c.laddr.ip, c.pid)
            for c in psutil.net_connections(kind="tcp")
            if c.status == psutil.CONN_LISTEN and c.laddr.port == port
        ]
    except (OSError, psutil.Error):
        # Include both families. The numeric foreign endpoint of a listener
        # has port zero, independent of the localized state label.
        rows = subprocess.run(
            ["netstat.exe", "-ano"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
            check=True,
            creationflags=NO_WINDOW,
        ).stdout.splitlines()
        table = [fields for fields in map(str.split, rows) if fields[:1] == ["TCP"]]
        # Windows always has TCP listeners. Output that cannot be read must not look like a free port.
        if not table or any(len(fields) < 5 or not fields[-1].isdecimal() for fields in table):
            raise OSError("Unreadable netstat output") from None
        listeners = []
        for fields in table:
            host, _, number = fields[1].rpartition(":")
            if fields[2].endswith(":0") and number == str(port):
                listeners.append((host.strip("[]"), int(fields[-1])))
        return listeners


def _port_conflict(host, port, pid):
    owner = f" by PID {pid}" if pid else " or reserved"
    return BridgeError(
        f"Port {port} on {host} is in use{owner}. Run dot_bridge gateway status and stop the other instance.",
        code="gateway_port_in_use",
    )


def _ip(host):
    address = ipaddress.ip_address(host)
    return getattr(address, "ipv4_mapped", None) or address


def _check_listeners(sock, host, port):
    wildcard = "::" if sock.family == socket.AF_INET6 else "0.0.0.0"
    try:
        address = _ip(host or wildcard)
    except ValueError:
        address = _ip(socket.getaddrinfo(host, port, sock.family, socket.SOCK_STREAM)[0][4][0])
    requested = [address]
    if address == ipaddress.IPv6Address("::") and not sock.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY):
        requested.append(ipaddress.IPv4Address("0.0.0.0"))
    # Windows reports a dual-stack wildcard in both tables, and a v6-only
    # wildcard only in the IPv6 table. No connection to an incumbent is needed.
    try:
        listeners = _windows_listeners(port)
    except (OSError, subprocess.SubprocessError) as exc:
        raise BridgeError(
            f"Could not check TCP listeners on port {port}. Check gateway status before retrying."
        ) from exc
    for endpoint, pid in listeners:
        existing = _ip(endpoint)
        if any(
            ip.version == existing.version and (ip == existing or ip.is_unspecified or existing.is_unspecified)
            for ip in requested
        ):
            raise _port_conflict(host, port, pid)


@contextmanager
def checked_bind(sock, address):
    host, port = address[:2]
    windows = sys.platform == "win32"
    if windows:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        if port:
            _check_listeners(sock, host, port)
    try:
        yield
    except OSError as exc:
        if not port or (exc.errno != errno.EADDRINUSE and getattr(exc, "winerror", None) not in (10013, 10048)):
            raise
        from .gateway import _listener_pid

        raise _port_conflict(host, port, _listener_pid(port, host)) from exc
    if windows and port:
        # Still bound but not listening. Every LISTEN row belongs to another
        # socket, including rows from this process. The caller owns cleanup.
        _check_listeners(sock, *sock.getsockname()[:2])
