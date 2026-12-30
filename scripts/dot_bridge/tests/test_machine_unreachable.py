# SPDX-License-Identifier: 0BSD
"""A prolonged outage should need neither constant SSH logins nor a manual restart."""

import asyncio
import logging
from types import SimpleNamespace

import pytest

from dot_bridge import machine_supervisor as service, machines
from dot_bridge.errors import BridgeError


def test_backoff_wake_and_recovery(tmp_path, monkeypatch, caplog):
    owner = service.Supervisor(tmp_path, "test", "test")
    owner.machines["a"] = {}
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(service, "time", SimpleNamespace(time=lambda: clock.now, monotonic=lambda: clock.now))
    monkeypatch.setattr(service, "START_GAP_S", 0)
    caplog.set_level(logging.INFO, logger=service.log.name)
    waits = []

    async def no_conflict(row):
        return []

    async def attempt(name):
        if len(waits) == 4:
            owner.set_state(name, "up", port=1)
            owner.states[name]["attempts"] = 0
            return clock.now, "silent"
        return None, "ssh exit 255"

    class Finished(Exception):
        pass

    async def wait_for(event, delay):
        event.close()
        waits.append(delay)
        if len(waits) in (3, 4):
            row = owner.states["a"]
            assert row["state"] == "unreachable"
            assert row["since"] == 100
            assert delay == 1800 and row["retry_at"] == clock.now + delay
            assert "not reachable since" in row["notice"]
            for cmd in ("machine check a", "machine remove a"):
                assert cmd in row["notice"] and cmd in caplog.text
            if len(waits) == 3:
                return  # On demand.
        else:
            assert delay < 90
            if len(waits) == 5:
                assert "notice" not in owner.states["a"]
                raise Finished
        clock.now += 600 if len(waits) <= 2 else delay
        raise TimeoutError

    monkeypatch.setattr(owner, "config_conflicts", no_conflict)
    monkeypatch.setattr(owner, "connection", attempt)
    monkeypatch.setattr(asyncio, "wait_for", wait_for)
    with pytest.raises(Finished):
        asyncio.run(owner.tunnel("a"))
    assert caplog.text.count("not reachable since") == 1


def test_background_read_keeps_quiet_but_check_tries(tmp_path, monkeypatch):
    folder = machines.folder(tmp_path)
    monkeypatch.setattr(machines, "machine", lambda *_: dict(dir="work"))
    state = dict(tunnels={"a": dict(state="unreachable", notice="a not reachable since yesterday")})
    monkeypatch.setattr(machines, "read_json", lambda _: state)
    monkeypatch.setattr(machines, "_running", lambda *_: True)
    calls = []

    def refused(*args):
        calls.append(args)
        raise BridgeError("failed", code="machine_unreachable")

    monkeypatch.setattr(machines, "_by_ssh", refused)
    for op in ("list", "poll", "lookup"):
        with pytest.raises(BridgeError, match="not reachable since"):
            machines.call(tmp_path, "a", op)
    assert not calls
    with pytest.raises(BridgeError):
        machines.call(tmp_path, "a", "check")
    assert len(calls) == 1
    assert (folder / "wake-a").exists()


def test_reports_even_without_workers(tmp_path, monkeypatch):
    import sys
    from contextlib import nullcontext

    from dot_bridge import machine_workers, machine_work

    machines.add(tmp_path, "a", ssh_program=sys.executable)
    notice = "a not reachable since 10:30 UTC. Retry with machine check a or forget it with machine remove a."
    state = dict(tunnels={"a": dict(state="unreachable", notice=notice)})
    monkeypatch.setattr(machines, "supervisor", lambda _: state)
    monkeypatch.setattr(machines, "read_json", lambda _: state)
    monkeypatch.setattr(machines, "_running", lambda *_: True)
    monkeypatch.setattr(machines, "_by_ssh", lambda *_: pytest.fail("status started SSH"))
    monkeypatch.setattr(machine_work, "manager_for", lambda *_: nullcontext(None))
    monkeypatch.setattr(machine_work.compute_job, "running_leases", lambda *_: [])
    assert machines.listing(tmp_path)["machines"][0]["tunnel"]["notice"] == notice
    args = SimpleNamespace(name="a", machine_action="status", as_json=True)
    out = []
    machines._work(args, tmp_path, lambda value, **_: out.append(value))
    assert out == [dict(workers=[], notice=notice)]
    args.name = None
    result, _ = machine_work.command(tmp_path, args)
    assert notice in result["errors"]["worker/a"]
    team = SimpleNamespace(root=tmp_path / ".dot_bridge" / "workers", call=lambda *_: {})
    assert machine_workers.call(team, "capabilities", {}, None)["machines"]["unreachable"] == {"a": notice}


def test_tunnel_does_not_record_unrecognized_codes(tmp_path):
    owner = service.Supervisor(tmp_path, "test", "test")

    async def run():
        stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
        stdout.feed_data(b'DOT-BRIDGE-MACHINE {"error":{"code":"private-text"}}\n')
        stdout.feed_eof()
        stderr.feed_eof()

        async def wait():
            return 255

        child = SimpleNamespace(stdout=stdout, stderr=stderr, stdin=SimpleNamespace(write=lambda _: None), wait=wait)
        return await owner.exchange("a", dict(dir="work"), 1, child)

    assert asyncio.run(run()) == (None, "invalid_response")
