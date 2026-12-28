# SPDX-License-Identifier: 0BSD
"""A port for a program that a test starts later (not a test module).

Several test programs run side by side. A port of the system that a test only looks up and lets go can be taken by
any of them, or by an outgoing connection, before the program under test binds it. These ports lie below the range
that Linux and Windows give out themselves. Each one stays reserved until this test program ends: its UDP twin is
bound, and every other test program that uses this helper sees that. The TCP port stays free for the program.
"""

import os
import random
import socket

# Linux gives out 32768 and up, Windows 49152 and up. The gateways of a user are below 20000.
FIRST, LAST = 20000, 32000
_twins: dict[int, socket.socket] = {}
_order = random.Random(os.urandom(8))


def free_port() -> int:
    for port in _order.sample(range(FIRST, LAST), LAST - FIRST):
        twin = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            twin.bind(("127.0.0.1", port))
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", port))
        except OSError:
            twin.close()
            continue
        _twins[port] = twin
        return port
    raise RuntimeError("no free port for a test")
