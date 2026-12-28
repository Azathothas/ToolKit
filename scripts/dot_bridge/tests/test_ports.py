# SPDX-License-Identifier: 0BSD
"""The ports of the tests stay reserved between the look and the use."""

import socket
import subprocess
import sys
from pathlib import Path

import pytest
from ports import FIRST, LAST, free_port

ASK = "import random, ports; ports._order = random.Random(7); print(ports.free_port(), flush=True); input()"


def test_test_programs_never_get_the_same_port():
    """Both look in the same order, so the second one meets the port of the first."""
    folder = Path(__file__).parent
    programs = [
        subprocess.Popen([sys.executable, "-c", ASK], cwd=folder, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        for _ in range(3)
    ]
    try:
        found = [int(p.stdout.readline()) for p in programs]
    finally:
        for p in programs:
            p.communicate(b"\n", timeout=20)
    assert len(set(found)) == 3 and all(FIRST <= port < LAST for port in found)


def test_a_reserved_port_is_free_for_the_program_and_never_given_twice():
    found = {free_port() for _ in range(50)}
    assert len(found) == 50
    for port in found:
        with socket.create_server(("127.0.0.1", port)):
            pass


@pytest.mark.skipif(not Path("/proc/sys/net/ipv4/ip_local_port_range").exists(), reason="Linux only.")
def test_the_system_gives_out_none_of_these_ports():
    first = int(Path("/proc/sys/net/ipv4/ip_local_port_range").read_text().split()[0])
    assert LAST <= first
