# SPDX-License-Identifier: 0BSD
"""A tool deadline can expire while another gateway holds the registry lock."""

import errno
import time
from unittest.mock import MagicMock as Mock

import pytest
from filelock import FileLock
from test_worker_plane import drain, fakes as fakes, tool_req


def waiting(pool, asb):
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
    return session, handle


@pytest.mark.parametrize(
    "owner", ["here", "no record", "disk full", "no access", "moved", "moved, disk full", "locked", "moved, locked"]
)
def test_tool_timeout_requires_ownership(fakes, monkeypatch, owner):
    pool, asb, _ = fakes
    session, handle = waiting(pool, asb)
    driver = handle._driver
    deadline = time.monotonic() + driver.tool_deadline_s + 1
    registry = pool.registry
    if owner == "no record":
        with registry.lock:
            registry.save({})
    if "moved" in owner:
        registry.update(session.key_hash, lambda row: dict(row, left_turn=driver.turn_id))

    def refuse(*_, **__):
        raise OSError(errno.ENOSPC if "full" in owner else errno.EACCES, "synthetic")

    if "full" in owner:
        monkeypatch.setattr(registry, "save", refuse)
    if owner == "no access":
        monkeypatch.setattr(registry, "lock", Mock(__enter__=Mock(side_effect=refuse), __exit__=Mock()))
    if "locked" in owner:
        registry.lock.timeout = 0
        with FileLock(registry.lock.lock_file):
            driver._check_tool_deadlines(deadline)
            # The reader stays, and it does not ask again at once.
            assert handle.status == "awaiting_tools" and [c.request_id for c in handle.pending_tool_calls()] == ["r1"]
            driver._check_tool_deadlines(deadline + 1)
        assert not asb.responses and not asb.interrupts
        registry.lock.timeout = 10
        deadline += 6
    if owner in ("disk full", "no access"):
        driver._check_tool_deadlines(deadline)
        assert handle.status == "awaiting_tools"
        assert not asb.responses and not asb.interrupts
        monkeypatch.undo()
        deadline += 6
    driver._check_tool_deadlines(deadline)
    monkeypatch.undo()

    if "moved" not in owner:
        assert len(asb.responses) == len(asb.interrupts) == 1
        assert session.tool_timeout_started(driver.turn_id) == (owner != "no record")
    else:
        assert not asb.responses and not asb.interrupts
        assert handle.status == "failed"


def test_a_result_during_a_busy_registry_answers_the_call(fakes):
    pool, asb, _ = fakes
    session, handle = waiting(pool, asb)
    driver = handle._driver
    pool.registry.lock.timeout = 0
    with FileLock(pool.registry.lock.lock_file):
        driver._check_tool_deadlines(time.monotonic() + driver.tool_deadline_s + 1)
        handle.submit_tool_output("r1", "done")
    driver._check_tool_deadlines(time.monotonic() + 2 * driver.tool_deadline_s)
    assert len(asb.responses) == 1 and "done" in str(asb.responses)
