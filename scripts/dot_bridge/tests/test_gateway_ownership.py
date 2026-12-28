# SPDX-License-Identifier: 0BSD
import os
import socket
import subprocess
import sys
import threading
import time

import pytest
from filelock import FileLock
from provider_harness import Harness
from test_worker_plane import done, make_pool, notif, tool_req
from test_worker_plane import fakes as fakes

from dot_bridge.worker_plane import WorkerElsewhere, WorkerPool


def test_listener_precedes_home_and_dispatcher(tmp_path):
    # The contender's sentinel stops the test before it could touch the worker registry.
    script = """
import sys
from pathlib import Path
from dot_bridge import cli, gateway, network_health
home = Path(sys.argv[1])
network_health.monitor = lambda *args: lambda: None
gateway.listener_started = lambda home, port, **kw: (home / 'ready').write_text(str(port))
if sys.argv[3] == 'probe':
    def forbidden(*a, **kw):
        raise AssertionError('dispatcher started before admission')
    cli.McpDispatcher = forbidden
sys.exit(cli.main(['--codex-home', str(home), 'serve', '--port', sys.argv[2], '--token', 'test']))
"""

    def command(port, mode):
        return [sys.executable, "-c", script, str(tmp_path), str(port), mode]

    with subprocess.Popen(command(0, "start")) as first:
        try:
            ready = tmp_path / "ready"
            deadline = time.monotonic() + 15
            while not ready.exists() and time.monotonic() < deadline and first.poll() is None:
                time.sleep(0.05)
            port = int(ready.read_text())
            result = subprocess.run(command(port, "probe"), capture_output=True, text=True, timeout=15)
            assert result.returncode and "AssertionError" not in result.stderr, result.stderr
            assert "port" in result.stderr.lower() and first.poll() is None
        finally:
            first.terminate()
            first.wait(timeout=10)


ACQUIRE = dict(model="model", effort=None, context_window=None, tools=[], developer_instructions=None)


@pytest.mark.parametrize("change", ["owner_gone", "row_lost", "new_generation"])
def test_a_living_gateway_goes_on_when_the_other_process_is_gone(fakes, change):
    pool, service, _ = fakes
    session = pool.acquire("conversation", **ACQUIRE)
    row = dict(pool._row(session.key_hash), owner="a" * 32)
    if change == "new_generation":
        row["generation"] += 1
    pool.registry.update(session.key_hash, lambda _: None if change == "row_lost" else row)
    again = pool.acquire("conversation", **ACQUIRE)
    assert (again is session) == (change != "new_generation")
    assert again.thread_id == session.thread_id and len(service.forks) == 1
    if change != "row_lost":
        assert again.generation == row["generation"] and pool._row(session.key_hash)["owner"] == pool.owner


def test_a_worker_of_another_living_process_comes_back_after_it_ends(fakes):
    pool, service, _ = fakes
    session = pool.acquire("conversation", **ACQUIRE)
    other = FileLock(str(pool.root / ("a" * 32 + ".owner")))
    pool.registry.update(session.key_hash, lambda row: dict(row, owner="a" * 32))
    with other:
        for _ in range(2):
            with pytest.raises(WorkerElsewhere) as refused:
                pool.acquire("conversation", **ACQUIRE)
            assert refused.value.code == "busy" and refused.value.idle
        assert pool._row(session.key_hash)["owner"] == "a" * 32
    assert pool.acquire("conversation", **ACQUIRE).thread_id == session.thread_id
    assert len(service.forks) == 1 and not service.archived


def test_a_lease_file_that_a_neighbour_removed_comes_back(fakes, tmp_path):
    # Releases up to 0.2.0 look at a new lease file just before its owner locks it, and remove it just after.
    pool, _, _ = fakes
    session = pool.acquire("conversation", **ACQUIRE)
    lease = pool.root / (pool.owner + ".owner")
    if os.name == "nt":
        with pytest.raises(PermissionError):
            lease.unlink()  # Windows keeps a file that its owner has open. Nobody can remove it.
        return
    lease.unlink()
    pool.acquire("conversation", **ACQUIRE)
    neighbour = make_pool(tmp_path, pool.backend, pool.asb)
    try:
        assert neighbour._row(session.key_hash)["owner"] == pool.owner
        with pytest.raises(WorkerElsewhere):
            neighbour.acquire("conversation", **ACQUIRE)
    finally:
        neighbour.close()


def test_a_neighbour_cannot_remove_a_lease_that_is_just_taken(fakes, tmp_path, monkeypatch):
    pool, _, _ = fakes
    looked, started, neighbours = threading.Event(), [], []
    alive = WorkerPool._owner_alive

    def start():
        neighbours.append(make_pool(tmp_path, pool.backend, pool.asb))

    def look(self, owner):
        found = alive(self, owner)
        if self is pool and not looked.is_set():
            looked.set()
            started.append(threading.Thread(target=start))
            started[0].start()
            started[0].join(0.5)  # The time between the look and the removal.
        return found

    fresh = "b" * 32
    (pool.root / (fresh + ".owner")).touch()  # Its owner has made it and has not locked it yet.
    monkeypatch.setattr("dot_bridge.worker_plane.secrets.token_hex", lambda size: fresh)
    monkeypatch.setattr(WorkerPool, "_owner_alive", look)
    pool.reconcile()
    started[0].join()
    try:
        assert neighbours[0].owner == fresh and alive(pool, fresh)
    finally:
        neighbours[0].close()


@pytest.mark.parametrize("proof", ["unreadable", "held"])
def test_a_record_that_nobody_can_retire_does_not_stop_the_conversation(tmp_path, monkeypatch, proof):
    """The gateway let an idle worker go. Another profile seems to hold its thread, or its records cannot be read."""
    gate = Harness(tmp_path)
    headers = {"thread-id": "stuck"}
    try:
        said = [{"role": "user", "content": "the first question"}]
        assert gate.post("/v1/responses", {**CHAT, "input": said}, headers).status_code == 200
        pool, thread = gate.pools[0], gate.asb.added[0]["thread"]
        (session,) = pool._sessions.values()
        pool._sessions.clear()
        pool.registry.update(session.key_hash, lambda row: dict(row, owner=None, owner_pid=None))
        monkeypatch.setattr(WorkerPool, "_peer_forks", lambda self: None if proof == "unreadable" else {thread})
        for number in range(3):
            said = [{"role": "user", "content": f"an edited question {number}"}]
            reply = gate.post("/v1/responses", {**CHAT, "input": said}, headers)
            assert reply.status_code == 200, reply.text
        assert thread not in gate.asb.archived and thread not in [turn["thread"] for turn in gate.asb.added[1:]]
    finally:
        gate.stop()


CHAT = {"model": "gpt-6.3-astra", "stream": False}


def successor(tmp_path, old):
    """A second gateway on the same home and service, as after a graceful restart."""
    new = Harness(tmp_path)
    new.asb = old.asb
    return new


@pytest.mark.parametrize("pause", [False, True])
def test_a_retiring_gateway_gives_its_free_conversations_away_at_once(tmp_path, pause):
    old = Harness(tmp_path)
    service, headers = old.asb, {"thread-id": "moving"}
    service.on_tool = lambda thread, turn, rid, out, ok: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="took " + out),
        done(thread, turn),
    ]
    if pause:
        service.script = lambda thread, turn, text: [tool_req(thread, turn, "r1", "local__exec_command", {"cmd": "x"})]
    items = [{"role": "user", "content": "one"}]
    tools = [{"type": "function", "name": "exec_command", "parameters": {"type": "object"}}]
    first = old.post("/v1/responses", {**CHAT, "input": items, "tools": tools}, headers).json()
    items += first["output"]
    new = successor(tmp_path, old)
    drain = None
    try:
        with socket.create_connection(("127.0.0.1", old.server.server_port)) as working:
            working.sendall(b"POST /v1/responses HTTP/1.1\r\n")  # Another request is still on its way.
            time.sleep(0.2)
            old.server.retiring.set()
            drain = threading.Thread(target=old.server.wait_for_connections, args=(20,))
            drain.start()
            if pause:
                items.append({"type": "function_call_output", "call_id": items[-1]["call_id"], "output": "done"})
                attach = service.attach

                def replay(tid, **kw):
                    yield from service.script(tid, service.added[0]["turn"], "")
                    yield from attach(tid, **kw)

                service.attach = replay
            else:
                items.append({"role": "user", "content": "two"})
            reply = new.post("/v1/responses", {**CHAT, "input": items, "tools": tools}, headers)
            assert reply.status_code == 200, reply.text
            assert drain.is_alive()
        assert len(service.forks) == 1 and not service.interrupts and not service.archived
        if pause:
            assert service.responses == [("r1", True, "done")] and len(service.added) == 1
        else:
            assert service.added[1]["thread"] == service.added[0]["thread"] and service.added[1]["text"] == "two"
        drain.join(10)
        assert not drain.is_alive()
    finally:
        new.stop()
        old.stop()


@pytest.mark.parametrize("wire", ["/v1/responses", "/v1/messages"])
def test_a_client_that_changes_the_gateway_goes_on_with_its_history(tmp_path, monkeypatch, wire):
    monkeypatch.setattr("dot_bridge.provider_bridge.HAND_OVER_WAIT_S", 0.2)
    old = Harness(tmp_path)
    service = old.asb
    if wire == "/v1/responses":
        headers, field = {"thread-id": "moving"}, "input"
    else:
        headers = {"x-claude-code-session-id": "moving", "anthropic-version": "2023-06-01"}
        field = "messages"
    body = {**CHAT, **({"max_tokens": 1000} if field == "messages" else {})}
    said = [{"role": "user", "content": "the first question"}]
    new = None
    try:
        assert old.post(wire, {**body, field: said}, headers).status_code == 200
        said += [{"role": "assistant", "content": "the first answer"}, {"role": "user", "content": "the second one"}]
        new = successor(tmp_path, old)
        for _ in range(2):
            reply = new.post(wire, {**body, field: said}, headers)
            assert reply.status_code == 200, reply.text
            answer = reply.json()["content" if field == "messages" else "output"]
            said += [{"role": "assistant", "content": answer}] if field == "messages" else answer
            said.append({"role": "user", "content": "one more"})
        moved = [turn for turn in service.added if turn["thread"] != service.added[0]["thread"]]
        assert len(moved) == 2 and len({turn["thread"] for turn in moved}) == 1
        assert all(text in moved[0]["text"] for text in ("the first question", "the first answer", "the second one"))
        assert moved[1]["text"] == "one more"
        # The first gateway keeps its worker. Nobody archived or stopped it.
        assert not service.archived and not service.interrupts
    finally:
        if new:
            new.stop()
        old.stop()
