# SPDX-License-Identifier: 0BSD
"""Binary streams and command recognition for OpenSSH's login commands."""

import os
import sys

TICKET = "DOT_BRIDGE_COMPUTE_TICKET"
RETRY = 75


def write_chunk(sink, data):
    try:
        sink.write(data)
        sink.flush()
    except OSError:
        if sink is getattr(sys.stdout, "buffer", None):
            # A failed flush can leave SSH bytes buffered. Python flushes stdout again at exit.
            with open(os.devnull, "wb") as discarded:
                os.dup2(discarded.fileno(), sink.fileno())
        raise


def stdio():
    """Unbuffered binary stdio, as OpenSSH expects from a ProxyCommand."""
    source = sys.stdin.buffer.raw if hasattr(sys.stdin.buffer, "raw") else sys.stdin.buffer
    if os.name == "nt":
        import msvcrt

        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
    return source, sys.stdout.buffer


def plain(argv):
    """(home, verb, host) of the command lines that the bridge itself writes into the settings of OpenSSH."""
    if len(argv) != 5 or (argv[0], argv[2]) != ("--codex-home", "compute") or argv[3] not in ("proxy", "known-host"):
        return None
    if argv[4].startswith("-") or not os.path.isabs(argv[1]) or argv[1].startswith("/") and os.name == "nt":
        return None
    return argv[1], argv[3], argv[4]
