# SPDX-License-Identifier: 0BSD
"""A second keep must not lose the lead that was chosen for the lease."""

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_lease_repair import running  # noqa: F401

from dot_bridge import compute_calls
from dot_bridge import compute_lifecycle as life


def chosen(manager):
    return manager.record(HANDLE)["compute"]["keep"].get("lead_seconds")


@pytest.mark.parametrize("again", [{}, {"duration": "48h"}], ids=["plain", "for"])
def test_keep_again_keeps_the_lead(running, again):  # noqa: F811
    manager = running.m
    assert not life.keep(manager, HANDLE, renew_below="5h")[1]
    assert not life.keep(manager, HANDLE, **again)[1]
    assert chosen(manager) == 18000


@pytest.mark.parametrize("until", ["on", "48h"])
def test_the_mcp_tool_keeps_it_too(running, until):  # noqa: F811
    manager = running.m
    assert not life.keep(manager, HANDLE, renew_below="5h")[1]
    assert not compute_calls.keep(manager, HANDLE, until)[1]
    assert chosen(manager) == 18000


def test_a_new_value_wins_and_off_forgets_it(running):  # noqa: F811
    manager = running.m
    assert not life.keep(manager, HANDLE, renew_below="5h")[1]
    assert not life.keep(manager, HANDLE, renew_below="1h")[1]
    assert chosen(manager) == 3600
    assert not life.keep(manager, HANDLE, off=True)[1]
    assert not life.keep(manager, HANDLE)[1]
    assert chosen(manager) is None
