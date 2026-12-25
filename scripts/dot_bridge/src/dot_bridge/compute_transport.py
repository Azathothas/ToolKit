"""SSH transports scoped to the authenticated environment and its lease daemon.

For the default transport, OpenSSH starts `dot_bridge compute proxy HANDLE` as its
ProxyCommand; that process opens one portal WebSocket and copies bytes between it and its own stdio. The
tailnet route connects directly to a certified enrolled guest. The exec-tunnel route remains reserved. The platform
route (compute_platform) needs no certification in advance and comes after these.
"""

import os
import sys
import time
from contextlib import contextmanager

from .compute_draft import require
from .compute_portal import session_cookie
from .errors import BridgeError

# Admission routes in failover order. The optional bulk transport is selected after admission.
ROUTES = ("portal", "tailnet", "tunnel")
ENABLED = ("portal",)
CHUNK = 1 << 20


@contextmanager
def route_phase(route, phase, attempt=1):
    """Expose only local stage names, timings and numeric exit codes in the route receipt."""
    started = time.monotonic()
    fields = dict(route=route, phase=phase, attempt=attempt, returncode=None)
    try:
        yield fields
    except Exception as exc:
        rc = getattr(exc, "returncode", fields["returncode"])
        fields["returncode"] = rc if type(rc) is int and -255 <= rc <= 255 else None
        # BridgeError redacts its message at construction. Subprocess errors can contain the entire argv.
        from .compute_errors import stderr_detail

        cause = stderr_detail(str(exc))[:160] if isinstance(exc, BridgeError) else type(exc).__name__
        fields.update(elapsed=round(time.monotonic() - started, 3), cause=cause)
        exc.route_failure = fields
        raise


def port_number(row):
    port = row["compute"]["ssh"]["port"]
    require(type(port) is int and 1024 <= port <= 65535, "Invalid lease daemon port.")
    return port


def portal_socket(asb, origin, token, *, connector=None, host_plane=False, kept=None):
    """One WebSocket to the lease relay. The portal session uses only the account bearer."""
    if connector is None:
        from .compute_socket import PortalSocket as connector

    def opened(cookie):
        return connector(
            origin.replace("https://", "wss://", 1) + "/ws",
            origin=origin,
            additional_headers={
                "Cookie": "__Host-portals_native_0=" + cookie,
                "X-Dot-Lease-Token": token,
                **({"X-Dot-Plane": "host"} if host_plane else {}),
            },
            compression=None,
            max_size=4 << 20,
            open_timeout=15,
            close_timeout=2,
        )

    if kept is None:
        return opened(session_cookie(asb, origin))
    if cookie := kept.read(asb, origin):
        try:
            return opened(cookie)
        except Exception as exc:
            if not kept.outlived(exc):
                raise
            # The portal can have ended the session early. One new sign-in decides.
    return opened(session_cookie(asb, origin, kept=kept))


def pump(ws, source, sink):
    from .compute_socket import pump as copy

    return copy(ws, source, sink, CHUNK)


def stdio():
    """Unbuffered binary stdio, as OpenSSH expects from a ProxyCommand."""
    source = sys.stdin.buffer.raw if hasattr(sys.stdin.buffer, "raw") else sys.stdin.buffer
    if os.name == "nt":
        import msvcrt

        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
    return source, sys.stdout.buffer
