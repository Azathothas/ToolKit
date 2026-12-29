# SPDX-License-Identifier: 0BSD
"""A tool deadline can expire while another gateway holds the registry lock."""

import time

import pytest
from filelock import FileLock
from test_worker_plane import drain, fakes as fakes, tool_req


@pytest.mark.parametrize("owner", ["here", "no record", "moved", "locked"])
def test_tool_timeout_requires_ownership(fakes, owner):
    pool, asb, _ = fakes
    asb.script = lambda thread, turn, _: [tool_req(thread, turn, "r1", "local__exec_command", {"cmd": "ls"})]
    session = pool.acquire(
        "conversation",
        model="m",
        effort="low",
        context_window=None,
        developer_instructions=None,
        tools=[{"type": "function", "name": "exec_command", "parameters": {"type": "object"}}],
    )
    handle = session.start_turn("go", model="m", effort="low")
    assert drain(handle)[-1].type == "tool_call"
    driver = handle._driver
    deadline = time.monotonic() + driver.tool_deadline_s + 1
    if owner == "no record":
        with pool.registry.lock:
            pool.registry.save({})
    elif owner != "here":
        pool.registry.update(session.key_hash, lambda row: dict(row, left_turn=driver.turn_id))
    if owner == "locked":
        pool.registry.lock.timeout = 0
        with FileLock(pool.registry.lock.lock_file):
            driver._check_tool_deadlines(deadline)
    else:
        driver._check_tool_deadlines(deadline)

    if owner in ("here", "no record"):
        assert len(asb.responses) == len(asb.interrupts) == 1
    else:
        assert not asb.responses and not asb.interrupts
        assert handle.status == "failed"
