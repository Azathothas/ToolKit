# SPDX-License-Identifier: 0BSD
"""Offline outage drill. No account, real upstream, production gateway or wall-clock outage."""

import json
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
import test_r17_p6 as pool_cases
from filelock import FileLock
from provider_harness import TOKEN, Harness, sse_events
from test_attach_circuit_cancel import HeldStream
from test_fix21_k1_replay import answer, lose, request
from test_fix32_g1 import answer_new, finish, new_question
from test_provider_bridge import codex_turn_script, completed, fixture, follow_up
from test_resilience import BODY, HEADERS, PATH
from test_worker_plane import FakeAsb, done, notif

from dot_bridge import __main__, affinity, cli, faults, fileio, media, replay
from dot_bridge import pool as pool_module
from dot_bridge.asb import ADMISSION_STARTED, RPC_METHODS, AsbClient
from dot_bridge.backend import DotsBackendClient
from dot_bridge.errors import AsbRpcError

base = pool_cases.base
config = pool_cases.config
gateway = pool_cases.gateway


@pytest.fixture
def drill(tmp_path, monkeypatch):
    clock = Mock(wraps=time)
    clock.time.return_value = time.time()
    clock.monotonic.return_value = 1000
    for module in (replay, affinity, faults):
        monkeypatch.setattr(module, "time", clock)
    pool_clock = Mock(wraps=time)
    pool_clock.time = clock.time
    monkeypatch.setattr(pool_module, "time", pool_clock)
    with faults.enabled(tmp_path, 12345) as switch:
        yield switch, clock


def advance(clock, seconds):
    clock.time.return_value += seconds
    clock.monotonic.return_value += seconds


def test_default_off(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_TEST_FAULTS", "1")
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client:
        assert faults.wrap(client) is client
        assert client.get("https://test.invalid", headers={"test-faults": "cut"}).status_code == 200
    assert not faults.status(tmp_path)


def test_explicit_entry_and_status(tmp_path, monkeypatch, capsys):
    common = ["dot_bridge", "--codex-home", str(tmp_path)]
    main = cli.main

    def run(argv):
        assert "--test-faults" not in argv
        switch = faults._current
        assert switch is not None
        switch.cut(1801)
        switch.check()
        switch.cut(420)
        switch.cut(900)
        assert 419 < switch.until - time.monotonic() <= 420

        status_args = common[1:] + ["gateway", "status", "--port", "18426", "--json"]
        assert faults.entry(status_args, cli._build_parser(), lambda: main(status_args)) == 0
        row = json.loads(capsys.readouterr().out)
        assert not row["running"] and row["test_faults"][0]["active"]
        return 0

    monkeypatch.setattr(cli, "main", run)
    monkeypatch.setattr(sys, "argv", common + ["serve", "--test-faults"])
    with pytest.raises(SystemExit) as exc:
        __main__.run()
    assert exc.value.code == 0 and faults._current is None and not faults.status(tmp_path)
    monkeypatch.setattr(sys, "argv", common + ["serve", "--test-faults", "--host", "0.0.0.0"])
    with pytest.raises(SystemExit) as exc:
        __main__.run()
    assert exc.value.code == 2 and faults._current is None


def test_status_waits_for_a_file_that_is_being_replaced(drill, tmp_path, monkeypatch):
    busy, read = [PermissionError("another program has it")] * 2, Path.read_text
    monkeypatch.setattr(fileio, "_transient", lambda exc: isinstance(exc, PermissionError))

    def read_text(path, *args, **kwargs):
        if path.name == "status.json" and busy:
            raise busy.pop()
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    assert len(faults.status(tmp_path)) == 1 and not busy


def test_loopback_stream(drill):
    switch, _ = drill
    ready = threading.Event()
    with socket.socket() as listener, ThreadPoolExecutor(1) as pool:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(3)

        def read():
            with (
                httpx.Client(trust_env=False, timeout=4) as raw,
                faults.wrap(raw).stream("GET", f"http://127.0.0.1:{listener.getsockname()[1]}/") as response,
            ):
                chunks = response.iter_raw()
                assert next(chunks) == b"a"
                ready.set()
                next(chunks)

        future = pool.submit(read)
        with listener.accept()[0] as peer:
            peer.settimeout(3)
            peer.recv(4096)
            peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\na")
            assert ready.wait(2)
            switch.cut(420)
            with pytest.raises(httpx.TransportError):
                future.result(2)


def test_circuit_preserves_channels_and_redacts_ledger(drill, monkeypatch):
    switch, _ = drill
    calls = []

    def handle(request):
        method = json.loads(request.content)["method"]
        calls.append(method)
        return httpx.Response(
            200, json={"response": {"turn": {"id": "private-turn"}, "admissionOutcome": ADMISSION_STARTED}}
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as raw:
        client = AsbClient(Mock(codex_home=None), http_client=raw, user_agent="test")
        monkeypatch.setattr(client, "_headers", lambda **kw: ({}, "unused"))
        client.add_user_message("private-thread", "private-text", client_user_message_id="private-msg")
        client.respond_server_request("private-thread", "private-tool", content_items=[])
        audit = (switch.root / "operations.jsonl").read_text()
        assert "private" not in audit
        assert [json.loads(s)["outcome"] for s in audit.splitlines()] == ["dispatch", "started", "dispatch", "ack"]
        switch.cut(420)
        for _ in range(3):
            with pytest.raises(AsbRpcError) as exc:
                client.unary(RPC_METHODS["ADD_USER_MESSAGE"], {})
            assert isinstance(exc.value.__cause__, httpx.ConnectError)
        for key in ("EXECUTE_COMMAND", "READ_FILE", "WRITE_FILE", "READ_DIRECTORY"):
            client.unary(RPC_METHODS[key], {})
            assert calls[-1] == RPC_METHODS[key]
        assert len(calls) == 6


@pytest.mark.parametrize("kind", ["asb", "backend"])
def test_control_interrupts_idle_stream_and_expires(drill, tmp_path, kind):
    switch, clock = drill
    held = HeldStream()
    ready = threading.Event()

    def handle(_):
        return httpx.Response(200, stream=held, extensions={"cancel_read": held.close})

    with httpx.Client(transport=httpx.MockTransport(handle)) as raw, ThreadPoolExecutor(1) as pool:
        cls = AsbClient if kind == "asb" else DotsBackendClient
        client = cls(Mock(), http_client=raw, user_agent="test")._client

        def read():
            with client.stream("GET", "https://test.invalid") as response:
                chunks = response.iter_raw()
                assert next(chunks) == b"\n"
                ready.set()
                next(chunks)

        future = pool.submit(read)
        assert ready.wait(2)
        command = switch.root / "command"
        staged = switch.root / "next"
        staged.write_text("420")
        staged.replace(command)
        with pytest.raises(httpx.ReadError):
            future.result(2)
        with switch.lock:
            assert faults.status(tmp_path)[0]["active"]
        with pytest.raises(httpx.ConnectError):
            client.request("GET", "https://test.invalid")
        with pytest.raises(ConnectionError):
            media._PinnedHTTPS("test.invalid", 2000)
        advance(clock, 420)
        switch.check()
        switch.cut(20)
        staged.write_text("0")
        staged.replace(command)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            rows = faults.status(tmp_path)
            if rows and not rows[0]["active"]:
                break
            time.sleep(0.01)
        else:
            pytest.fail("The outage control did not publish an inactive status")
        switch.check()


def offline_reads(asb, switch, monkeypatch):
    original = asb.list_turns

    def read(*args, **kwargs):
        switch.check()
        return original(*args, **kwargs)

    monkeypatch.setattr(asb, "list_turns", read)


def sweep(h, clock, *homes):
    advance(clock, replay.PENDING_TTL + 5)
    for home in (h.home, *homes):
        assert replay.status(home, None)["status"] == "idle"
        with replay.claim(home, "000" + "d" * 61):
            pass
        for path in replay._pending_paths(home):
            assert replay.Receipt(path).data["state"] == "retired"
    if router := h.server.state.dot_pool:
        store = router._store
        with store.lock(
            scope="sweep",
            deadline=None,
            fingerprint="abc",
            revision="r",
            explicit="x",
            previous="",
            prefixes=[],
            outputs=[],
            fallback="x",
        ):
            pass
        with store.transaction() as db:
            for table in ("routes", "pending", "completed"):
                assert not db.execute(f"SELECT 1 FROM {table}").fetchall()
    # The gateway owns its activity lease for its entire lifetime. Close it before checking all locks.
    h.server.state.shares.close()
    for lock in h.tmp.rglob("*.lock"):
        with FileLock(str(lock), timeout=0):
            pass


def drop_retries(h, body, headers, clock, monkeypatch, rows):
    monkeypatch.setattr(replay, "OUTAGE_HEARTBEAT_S", 0.05)
    for delay in (2, 4, 8):
        advance(clock, delay)
        with httpx.stream(
            "POST", h.base + PATH, json=body, headers={"Authorization": f"Bearer {TOKEN}", **headers}
        ) as r:
            assert r.status_code == 200, r.read()
            events = (sse_events(line)[0] for line in r.iter_lines() if line.startswith("data: "))
            assert next(events)["type"] == "response.created"
            assert next(events)["type"] == "response.in_progress"
        rows += 1
        assert h.log(rows)[-1]["status"] == 499


def test_held_retry_survives_commit_before_ack(tmp_path, drill, monkeypatch):
    switch, clock = drill
    h = Harness(tmp_path, fallback_plane="none")
    try:
        monkeypatch.setattr(replay, "OUTAGE_RETRY_S", 0.12)
        monkeypatch.setattr(replay, "OUTAGE_HEARTBEAT_S", 0.03)
        send = h.asb.add_user_message
        h.asb.script = lambda *_: []
        offline_reads(h.asb, switch, monkeypatch)

        def commit(t, text, **kw):
            accepted = send(t, text, **kw)
            turn = accepted["turn"]["id"]
            h.asb.listed_turns[t] = [
                dict(id=turn, status="IN_PROGRESS", clientUserMessageId=kw["client_user_message_id"])
            ]
            switch.cut(420)
            raise AsbRpcError("lost", status_code=504) from httpx.ReadError("reset")

        h.asb.add_user_message = commit
        assert request(h).status_code == 504
        (op,) = h.asb.added
        h.asb.add_user_message = send
        advance(clock, 2)
        with httpx.stream(
            "POST", h.base + PATH, json=BODY, headers={"Authorization": f"Bearer {TOKEN}", **HEADERS}
        ) as r:
            assert r.status_code == 200
            lines = r.iter_lines()
            events = (sse_events(line)[0] for line in lines if line.startswith("data: ") and line != "data: [DONE]")
            assert next(events)["type"] == "response.created"
            assert next(events)["type"] == "response.in_progress"
            finish(h, op["thread"], op["turn"])
            h.asb.listed_turns[op["thread"]][0]["clientUserMessageId"] = op["client_user_message_id"]
            advance(clock, 418)
            final = list(events)[-1]
            assert final["type"] == "response.completed" and final["response"]["output_text"] == "recovered", final
        assert completed(request(h))["output_text"] == "recovered" and h.asb.added == [op]
        sweep(h, clock)
    finally:
        h.stop()


def test_admitted_before_first_delta(tmp_path, drill, monkeypatch):
    switch, clock = drill
    h = Harness(tmp_path, fallback_plane="none")
    try:
        thread, message = lose(h)
        admitted = dict(answer(message), status="IN_PROGRESS", items=[])
        h.asb.listed_turns[thread] = [admitted]
        switch.cut(420)
        offline_reads(h.asb, switch, monkeypatch)
        drop_retries(h, BODY, HEADERS, clock, monkeypatch, 1)
        assert not h.asb.added
        assert replay.status(h.home, None)["status"] == "pending"
        advance(clock, 406)

        def reconnect(tid, **kw):
            assert tid == thread
            kw["on_connected"]()
            yield notif("itemAgentMessageDelta", threadId=tid, turnId=admitted["id"], delta="continued")
            yield done(tid, admitted["id"])

        h.asb.attach = reconnect
        result = request(h)
        assert completed(result)["output_text"] == "continued"
        assert request(h).content == result.content
        assert not h.asb.added and len(h.asb.listed_turns[thread]) == 1
        sweep(h, clock)
    finally:
        h.stop()


@pytest.mark.parametrize("over_bound", [False, True])
def test_lost_tool_ack_drop_resume(gateway, drill, monkeypatch, over_bound):
    h = gateway
    switch, clock = drill
    h.stop()
    members = {name: FakeAsb() for name in ("one", "two")}
    factory = h._pool

    def member_pool(ctx, bundle):
        return factory(ctx, bundle, asb=members[ctx.name])

    h.config["worker_pool_factory"] = member_pool
    h.start()
    for member in members.values():
        codex_turn_script(member, final="recovered")
    cap = fixture("codex_turn_request.json")
    headers = cap["headers"]
    first = completed(h.post(PATH, cap["body"], headers))
    body = follow_up(cap["body"], first["output"][-1], "one")
    body["input"][-2:-2] = first["output"][:-1]
    original, other = sorted(members.values(), key=lambda x: -len(x.added))
    h.asb = original
    (op,) = original.added
    thread, turn = op["thread"], op["turn"]
    original.listed_turns[thread] = [dict(id=turn, status="IN_PROGRESS")]
    offline_reads(original, switch, monkeypatch)
    seconds = replay.MAX_OUTAGE_S + 30 if over_bound else 420

    def lost(*args):
        assert original.responses == [("r1", True, "one")]
        switch.cut(seconds)
        raise AsbRpcError("lost") from httpx.ReadError("reset")

    original.on_tool = lost
    assert h.post(PATH, body, headers).status_code == 503
    drop_retries(h, body, headers, clock, monkeypatch, 2)
    owner = next(h.tmp / name for name, member in members.items() if member is original)
    assert replay.status(owner, None)["pending"]
    pool = h.server.state.dot_pool
    member = next(m for m in pool.config.members if m.profile.codex_home == owner)
    pool._store.note(member.account, code="upstream_unavailable", retry_after=seconds - 14)
    answer_new(other)
    control = h.post(PATH, dict(BODY, input="independent"), {"thread-id": "healthy", "Idempotency-Key": "control"})
    assert completed(control)["output_text"] == "new answer"
    assert len(other.added) == 1 and "independent" in other.added[0]["text"]
    if over_bound:
        advance(clock, replay.MAX_OUTAGE_S)
        conflict = h.post(PATH, body, headers)
        assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "conversation_conflict"
        advance(clock, 16)
    else:
        advance(clock, 406)
    assert len(original.added) == 1 and len(other.added) == 1
    switch.check()
    finish(h, thread, turn)
    answer_new(original)
    resumed = h.post(PATH, new_question(body), headers)
    assert completed(resumed)["output_text"] == "new answer"
    assert [a["thread"] for a in original.added] == [thread, thread]
    assert original.responses == [("r1", True, "one")] and len(other.added) == 1 and not other.responses
    # The replaced request gets its own answer back. It sends nothing again.
    assert completed(h.post(PATH, body, headers))["output_text"] == "recovered"
    assert len(original.added) == 2 and len(original.responses) == 1
    sweep(h, clock, *(m.profile.codex_home for m in pool.config.members))
