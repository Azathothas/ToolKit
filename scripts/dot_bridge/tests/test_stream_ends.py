# SPDX-License-Identifier: 0BSD
"""A stream that began never ends in silence. It ends with the error event of its protocol, and its row names a code.

A repeat with the same identity then reads the same turn."""

import json
import socket
import threading
import time

import httpx
import pytest
from provider_harness import TOKEN, Harness, sse_events
from test_answer_breaks import VERSION, streamed_text
from test_fix22_g4 import rows
from test_fix24_turns import ANSWER, PATHS, Turn, consume, request
from test_fix32_g1 import setup_pool
from test_fix41_recovery import fast as fast
from test_worker_plane import done, notif

from dot_bridge.asb import RPC_METHODS, AsbTurnDriver
from dot_bridge.errors import AsbRpcError, AuthError
from dot_bridge.http_server import GatewayServer
from dot_bridge.provider_bridge import Exchange
from dot_bridge.replay import LiveStream, Receipt

HEADERS = {**VERSION, "idempotency-key": "one", "thread-id": "conversation"}
FINAL = {"string2": "MESSAGE_PHASE_STRING2_FINAL_ANSWER"}


@pytest.fixture
def h(tmp_path):
    server = Harness(tmp_path, confirm_wait_seconds=0)
    server.asb.script = lambda t, u, _: [
        notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="Found ", itemId="m")
    ]
    try:
        yield server
    finally:
        server.stop()


class Reader(threading.Thread):
    """A client that reads until the connection ends, and keeps what it got."""

    def __init__(self, h, path):
        super().__init__(daemon=True)
        self.h, self.path, self.text, self.status = h, path, "", None
        self.begun = threading.Event()
        self.start()

    def run(self):
        headers = {**HEADERS, "Authorization": f"Bearer {TOKEN}"}
        body = request(self.path, True)
        try:
            with httpx.stream("POST", self.h.base + self.path, json=body, headers=headers, timeout=20) as reply:
                self.status = reply.status_code
                for part in reply.iter_text():
                    self.text += part
                    if "Found" in self.text:
                        self.begun.set()
        except httpx.TransportError:
            pass

    def error(self, seconds=20):
        """The code of the last event, which must be the error event of the protocol."""
        self.join(seconds)
        assert not self.is_alive(), "The stream never ended."
        last = sse_events(self.text)[-1]
        if self.path == PATHS[0]:
            assert last["type"] == "response.failed", last
            return last["response"]["error"]["code"]
        assert last.get("error"), last
        return last["error"].get("code") or last["error"]["type"]


def heal(h):
    """The service answers again, and the turn has ended in the meantime."""
    [turn] = h.asb.added
    h.asb.stopped_turns.clear()  # The stop at the deadline came too late: the turn had ended well.
    h.asb.listed_turns[turn["thread"]] = [{"id": turn["turn"], "status": "completed"}]
    item = {"agentMessage": {"id": "m", "text": ANSWER, "phase": FINAL}}
    h.asb.list_items = lambda *_, **__: {"data": {"values": [item]}}


def repeat_reads_the_same_turn(h, path):
    end = time.monotonic() + 15
    while (reply := h.post(path, request(path, True), HEADERS)).status_code in (503, 529) and time.monotonic() < end:
        time.sleep(1)
    assert reply.status_code == 200, reply.text
    assert streamed_text(reply, path) == ANSWER
    assert len(h.asb.added) == 1


def cut(h, error):
    """The connection to the service ends, and every new one fails."""
    [turn] = h.asb.added

    def broken(*_, **__):
        raise error()
        yield

    def unreadable(*_, **__):
        raise error()

    h.asb.saved = h.asb.attach, h.asb.list_turns
    h.asb.attach, h.asb.list_turns = broken, unreadable
    h.asb.feed(turn["thread"]).put(None)


def offline():
    return AsbRpcError("no way to the service", method=RPC_METHODS["ATTACH"], rpc_code=2, status_code=500)


def signed_out():
    return AuthError("signed out", code="refresh_failed")


@pytest.mark.parametrize("pool", [False, True], ids=["one-account", "pool"])
@pytest.mark.parametrize("path", PATHS)
def test_member_that_falls_out(h, monkeypatch, fast, path, pool):
    if pool:
        setup_pool(h, monkeypatch)
    reader = Reader(h, path)
    assert reader.begun.wait(10)
    cut(h, signed_out)
    assert reader.error()
    [row] = rows(h)
    assert row["error_code"], row
    h.asb.attach, h.asb.list_turns = h.asb.saved
    heal(h)
    repeat_reads_the_same_turn(h, path)


@pytest.mark.parametrize("path", PATHS)
def test_no_way_back_until_the_deadline(h, monkeypatch, fast, path):
    stream_end = AsbTurnDriver._on_stream_end

    def little_time_left(driver, exc):
        driver.turn_timeout_s = min(driver.turn_timeout_s, driver.busy_s + 3)
        stream_end(driver, exc)

    monkeypatch.setattr(AsbTurnDriver, "_on_stream_end", little_time_left)
    reader = Reader(h, path)
    assert reader.begun.wait(10)
    cut(h, offline)
    assert reader.error()
    [row] = rows(h)
    assert row["error_code"] == "turn_timeout", row
    h.asb.attach, h.asb.list_turns = h.asb.saved
    heal(h)
    repeat_reads_the_same_turn(h, path)


@pytest.mark.parametrize("path", PATHS)
def test_gateway_that_stops(h, path):
    reader = Reader(h, path)
    assert reader.begun.wait(10)
    h.stop()
    assert reader.error()
    [row] = rows(h)
    assert row["error_code"], row
    assert not h.asb.interrupts
    h.start()
    heal(h)
    repeat_reads_the_same_turn(h, path)


@pytest.fixture
def stuck(monkeypatch):
    """The handler of an answer is in a long call, or a full machine gives it no time. It does not see the stop."""
    free, held = threading.Event(), []
    stream = Exchange.stream

    def hang(self, wait):
        for out in stream(self, wait):
            yield out
            if out.kind == "text":
                held.append(self)
                free.wait(30)

    monkeypatch.setattr(Exchange, "stream", hang)
    yield held
    free.set()


def ends(text):
    """How many events of an answer say that it is over."""
    last = ("response.completed", "response.failed", "message_stop", "error")
    return sum(e.get("type") in last or "error" in e for e in sse_events(text)) + text.count("data: [DONE]")


@pytest.mark.parametrize("path", PATHS)
def test_a_stopping_gateway_ends_an_answer_whose_handler_hangs(h, stuck, path):
    readers = [Reader(h, path)]
    assert readers[0].begun.wait(10)
    readers.append(Reader(h, path))  # The same request again joins the first.
    assert readers[1].begun.wait(10)
    h.stop()
    assert stuck
    for reader in readers:
        assert reader.error(5)
        assert ends(reader.text) == 1
    if path == PATHS[0]:
        events = sse_events(readers[0].text)
        assert [e["sequence_number"] for e in events] == list(range(len(events)))
        assert events[-1]["response"]["id"] == events[0]["response"]["id"]
        assert events[-1]["response"]["error"]["code"] == "stream_lost"


@pytest.mark.parametrize("path", PATHS)
def test_a_stopping_gateway_ends_an_answer_from_a_room(h, path):
    """A room says nothing until its whole answer is there. The stream has only signs of life before."""
    free, asked = threading.Event(), threading.Event()

    def slow(*_, **__):
        asked.set()
        free.wait(30)
        return {"status": "completed", "dot": "Dot", "text": "ROOM_REPLY"}

    h.bundle.delegates.delegate.side_effect = slow
    h.config.update(force_plane="room")
    h.restart()
    reader = Reader(h, path)
    try:
        assert asked.wait(10)
        until = time.monotonic() + 10
        while not reader.text and time.monotonic() < until:
            time.sleep(0.05)
        assert reader.text
        h.stop()
        assert reader.error(5)
        assert ends(reader.text) == 1
    finally:
        free.set()


@pytest.mark.parametrize("path", PATHS)
def test_a_stopping_gateway_adds_nothing_to_a_finished_answer(h, monkeypatch, path):
    """The bookkeeping behind the last event can take longer than the stop."""
    free, after = threading.Event(), threading.Event()
    answered = GatewayServer.answered
    server = h.server

    def slow(self, connection):
        if self is server:  # A handler of the test before can still be on its way out.
            after.set()
            free.wait(30)
        return answered(self, connection)

    monkeypatch.setattr(GatewayServer, "answered", slow)
    reader = Reader(h, path)
    assert reader.begun.wait(10)
    heal(h)
    [turn] = h.asb.added
    h.asb.feed(turn["thread"]).put(done(turn["thread"], turn["turn"]))
    assert after.wait(10)
    try:
        h.stop()
        reader.join(5)
        assert not reader.is_alive()
        assert ends(reader.text) == 1 and "stream_lost" not in reader.text
    finally:
        free.set()


@pytest.mark.parametrize("fault", [PermissionError("denied"), OSError(28, "disk full"), RuntimeError("a bug")])
@pytest.mark.parametrize("path", PATHS)
def test_fault_of_the_gateway_itself(h, monkeypatch, path, fault):
    """No fault of ours may look like a client that left."""
    publish, broken = Receipt.publish, [fault]

    def fail_once(self, *args, **kwargs):
        if broken:
            raise broken.pop()
        return publish(self, *args, **kwargs)

    monkeypatch.setattr(Receipt, "publish", fail_once)
    reader = Reader(h, path)
    assert reader.begun.wait(10)
    heal(h)
    [turn] = h.asb.added
    h.asb.feed(turn["thread"]).put(None)
    assert reader.error()
    [row] = rows(h)
    assert row["status"] != 499 and row["error_code"], row
    repeat_reads_the_same_turn(h, path)


@pytest.mark.parametrize("path", PATHS)
def test_stream_that_ends_without_an_end(h, monkeypatch, path):
    stream = Exchange.stream

    def short(self, wait):
        for out in stream(self, wait):
            yield out
            if out.kind == "text":
                return

    monkeypatch.setattr(Exchange, "stream", short)
    reader = Reader(h, path)
    assert reader.error()
    assert rows(h)[0]["error_code"] == "stream_lost"


@pytest.mark.parametrize("finishes", [True, False], ids=["finished", "running"])
@pytest.mark.parametrize("path", PATHS)
def test_client_that_left_has_a_code(h, path, finishes, monkeypatch):
    gone = threading.Event()
    abandoned = LiveStream.abandoned

    def observed(flight, disconnected):
        result = abandoned(flight, disconnected)
        if flight.owner_gone:
            gone.set()
        return result

    monkeypatch.setattr(LiveStream, "abandoned", observed)
    if not finishes:
        monkeypatch.setattr("dot_bridge.replay.READER_GRACE_S", 0)
        interrupt = AsbTurnDriver.interrupt

        def acknowledged(driver, *args, **kwargs):
            interrupt(driver, *args, **kwargs)
            # Let the reader process the interruption before the caller can detach it.
            assert driver.wait(10) == "interrupted"

        monkeypatch.setattr(AsbTurnDriver, "interrupt", acknowledged)
    headers = {**HEADERS, "Authorization": f"Bearer {TOKEN}"}
    with httpx.stream("POST", h.base + path, json=request(path, True), headers=headers, timeout=10) as reply:
        for part in reply.iter_text():
            if "Found" in part:
                break
    assert gone.wait(10)
    [turn] = h.asb.added
    if finishes:
        heal(h)
        h.asb.feed(turn["thread"]).put(done(turn["thread"], turn["turn"]))
    end = time.monotonic() + 20
    while not (seen := rows(h, 1)) and time.monotonic() < end:
        time.sleep(0.2)
    # A turn that nobody comes back for is given up after a while. Its row has a code of its own.
    assert (seen[0]["status"], seen[0]["error_code"]) == (499, "client_disconnected" if finishes else "stream_lost")
    if finishes:
        assert seen[0]["outcome"] == "completed"
        repeat_reads_the_same_turn(h, path)


def test_client_that_reads_too_slowly_is_told_at_once(h, monkeypatch):
    """A full connection cannot carry an event. The gateway closes it and does not go on in silence."""
    from dot_bridge import replay

    h.asb.script = lambda t, u, _: [
        notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="Found " + "x" * 200_000, itemId="m")
        for _ in range(100)
    ]
    raw = json.dumps(request(PATHS[0], True)).encode()
    head = "".join(f"{k}: {v}\r\n" for k, v in {**HEADERS, "Authorization": f"Bearer {TOKEN}"}.items())
    monkeypatch.setattr(replay, "STREAM_WRITE_S", 1.0, raising=False)
    with socket.create_connection(h.server.server_address[:2]) as client:
        client.sendall(
            f"POST {PATHS[0]} HTTP/1.1\r\nHost: 127.0.0.1\r\n{head}Content-Length: {len(raw)}\r\n\r\n".encode()
        )
        client.sendall(raw)
        time.sleep(4)
        # The turn still runs. The client reads what was on its way, and then the end.
        client.settimeout(5)
        while client.recv(1 << 20):
            pass
    assert len(h.asb.added) == 1


@pytest.mark.parametrize("plane", ["worker", "subagent", "pool"])
@pytest.mark.parametrize("state", ["running", "attach", "completed", "unknown"])
def test_repeat_after_reader_timeout(h, monkeypatch, plane, state):
    """The tunnel closes after partial text. The same POST arrives after the last reader left."""
    monkeypatch.setattr("dot_bridge.replay.READER_GRACE_S", 0)
    if plane == "pool":
        setup_pool(h, monkeypatch)
    if plane == "subagent":
        h.config.update(force_plane=plane, allow_codex_credits=True)
        h.restart()
    path = PATHS[0]
    body = request(path, True)
    if state == "completed":
        scenario = Turn(h.asb, "ordinary")
        for stage in ("first", "second"):
            previous = h.post(path, body, {**HEADERS, "idempotency-key": stage})
            consume(previous, path, body)
        h.asb.on_tool = lambda *_: [scenario.delta(2, "Found ")]
    headers = {**HEADERS, "Authorization": f"Bearer {TOKEN}"}
    with httpx.stream("POST", h.base + path, json=body, headers=headers, timeout=10) as reply:
        first = ""
        deadline = time.monotonic() + 10
        for part in reply.iter_text():
            assert time.monotonic() < deadline
            first += part
            if "Found" in first:
                break
        assert "Found" in first
    response_id = sse_events(first)[0]["response"]["id"]
    row = rows(h, 3 if state == "completed" else 1)[-1]
    assert row["status"] == 499
    assert row["error_code"] == "stream_lost", row
    [turn] = h.asb.added
    thread, turn_id = turn["thread"], turn["turn"]
    h.asb.script = lambda t, u, _: [done(t, u)]  # A duplicate start must fail the test promptly.
    if state == "unknown":
        monkeypatch.setattr("dot_bridge.replay.POLL_S", 0.1)
        h.asb.listed_turns[thread] = []
        for _ in range(6):
            retry = h.post(path, body, HEADERS)
            assert retry.status_code == 503, retry.text
            error = retry.json()["error"]
            assert error["code"] == "upstream_unavailable"
            assert error["reconcile_after"] == int(retry.headers["Retry-After"]) > 0
    if state in ("running", "attach"):
        running = dict(id=turn_id, status="TURN_STATUS_IN_PROGRESS")
        h.asb.listed_turns[thread] = [running] if state == "running" else []

        def reattach(t, **kwargs):
            assert t == thread
            kwargs["on_connected"]()
            yield notif("itemAgentMessageDelta", threadId=t, turnId=turn_id, delta=ANSWER, itemId="m")
            yield done(t, turn_id)

        h.asb.attach = reattach
    else:
        heal(h)
        if state == "completed":
            h.restart()
    retry = h.post(path, body, HEADERS)
    assert retry.status_code == 200, retry.text
    assert streamed_text(retry, path) == ANSWER
    assert sse_events(retry.text)[-1]["response"]["id"] == response_id
    assert not h.asb.interrupts
    assert streamed_text(h.post(path, body, HEADERS), path) == ANSWER
    assert len(h.asb.added) == 1
    if state == "completed":
        assert [rid for rid, _, _ in h.asb.responses] == ["r0", "r1"]


@pytest.mark.parametrize("plane", ["worker", "subagent", "pool"])
@pytest.mark.parametrize("fails", [1, 2])
def test_a_turn_that_failed_after_the_cut_gets_a_new_try(h, monkeypatch, plane, fails):
    """The repeat joined the failed turn each time. The user would read the same error for ever."""
    monkeypatch.setattr("dot_bridge.replay.READER_GRACE_S", 0)
    if plane == "pool":
        setup_pool(h, monkeypatch)
    if plane == "subagent":
        h.config.update(force_plane=plane, allow_codex_credits=True)
        h.restart()
    path, error = PATHS[0], {"message": "synthetic"}
    body, headers = request(path, True), {**HEADERS, "Authorization": f"Bearer {TOKEN}"}
    with httpx.stream("POST", h.base + path, json=body, headers=headers, timeout=10) as reply:
        assert any("Found" in part for part in reply.iter_text())
    assert rows(h, 1)[-1]["error_code"] == "stream_lost"
    [turn] = h.asb.added
    first = turn["thread"]
    h.asb.listed_turns[first] = [dict(id=turn["turn"], status="TURN_STATUS_FAILED", error=error)]

    def script(thread, turn, text):
        rows = h.asb.listed_turns.setdefault(thread, [])
        if len(h.asb.added) <= fails:
            rows.insert(0, dict(id=turn, status="TURN_STATUS_FAILED", error=error))
            return [notif("error", threadId=thread, turnId=turn, error=error, willRetry=False)]
        rows.insert(0, dict(id=turn, status="TURN_STATUS_COMPLETED"))
        return [
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=ANSWER, itemId="m"),
            done(thread, turn),
        ]

    h.asb.script = script
    for tried in range(1, 9):
        retry = h.post(path, body, HEADERS)
        if retry.status_code == 200 and sse_events(retry.text)[-1]["type"] == "response.completed":
            break
    assert streamed_text(retry, path) == ANSWER
    assert len(h.asb.added) == fails + 1 and tried <= fails + 1
    if fails == 2:  # The cut turn counts too. After two failures in a row the thread is left for a new one.
        assert h.asb.added[-1]["thread"] != first
    assert streamed_text(h.post(path, body, HEADERS), path) == ANSWER and len(h.asb.added) == fails + 1


def test_repeat_can_join_the_only_producer_on_subagent(h, monkeypatch):
    h.config.update(force_plane="subagent", allow_codex_credits=True, max_concurrent=1)
    h.restart()
    joined = threading.Event()
    follow = LiveStream.follow

    def observed(self, handler):
        joined.set()
        return follow(self, handler)

    monkeypatch.setattr(LiveStream, "follow", observed)
    first = Reader(h, PATHS[0])
    assert first.begun.wait(10)
    other = Reader(h, PATHS[0])
    followed = joined.wait(3)
    [turn] = h.asb.added
    heal(h)
    h.asb.feed(turn["thread"]).put(done(turn["thread"], turn["turn"]))
    for reader in (first, other):
        reader.join(10)
        assert not reader.is_alive() and reader.status == 200
    assert followed and first.text == other.text
    assert sse_events(other.text)[-1]["type"] == "response.completed"
    assert len(h.asb.added) == 1


def test_large_frame_keeps_flowing_while_client_reads(h, monkeypatch):
    """One delta takes longer than the write timeout, with steady progress."""
    monkeypatch.setattr("dot_bridge.replay.STREAM_WRITE_S", 1.0)
    original = h.server.RequestHandlerClass._start_sse

    def small_buffer(handler, *args, **kwargs):
        handler.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
        return original(handler, *args, **kwargs)

    monkeypatch.setattr(h.server.RequestHandlerClass, "_start_sse", small_buffer)
    text = "x" * 2_000_000
    h.asb.script = lambda t, u, _: [
        notif("itemAgentMessageDelta", threadId=t, turnId=u, delta=text, itemId="m"),
        done(t, u),
    ]
    headers = {**HEADERS, "Authorization": f"Bearer {TOKEN}"}
    path = PATHS[0]
    with httpx.stream("POST", h.base + path, json=request(path, True), headers=headers, timeout=8) as response:
        assert response.status_code == 200
        chunks = []
        start = time.monotonic()
        for chunk in response.iter_bytes(chunk_size=32768):
            chunks.append(chunk)
            if time.monotonic() - start < 1.6:
                time.sleep(0.04)
    data = b"".join(chunks)
    assert b"event: response.completed" in data, len(data)
    assert sse_events(data.decode())[-1]["response"]["output_text"] == text
    assert not h.asb.interrupts


def test_a_steady_slow_reader_gets_two_large_events(h, monkeypatch):
    """Each event needs several times the write timeout, and the client takes a little all the time."""
    monkeypatch.setattr("dot_bridge.replay.STREAM_WRITE_S", 1.0)
    original = h.server.RequestHandlerClass._start_sse

    def small_buffer(handler, *args, **kwargs):
        handler.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 32768)
        return original(handler, *args, **kwargs)

    monkeypatch.setattr(h.server.RequestHandlerClass, "_start_sse", small_buffer)
    text = "x" * 1_000_000
    h.asb.script = lambda t, u, _: [
        notif("itemAgentMessageDelta", threadId=t, turnId=u, delta=text, itemId="m"),
        done(t, u),
    ]
    raw = json.dumps(request(PATHS[0], True)).encode()
    head = "".join(f"{k}: {v}\r\n" for k, v in {**HEADERS, "Authorization": f"Bearer {TOKEN}"}.items())
    with socket.socket() as client:
        client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 32768)
        client.connect(h.server.server_address[:2])
        client.settimeout(10)
        client.sendall(
            f"POST {PATHS[0]} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n{head}"
            f"Content-Length: {len(raw)}\r\n\r\n".encode()
        )
        client.sendall(raw)
        got = bytearray()
        while part := client.recv(16384):
            got += part
            time.sleep(0.02 if len(got) < 3 * len(text) else 0)
    assert b"event: response.completed" in got and got.endswith(b"}}\n\n"), (len(got), bytes(got[-200:]))
    assert not h.asb.interrupts


@pytest.mark.parametrize("path", PATHS)
def test_replacement_logs_a_stream_cut_short_by_process_death(tmp_path, path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    script = """
import sys, threading
from pathlib import Path
from provider_harness import Harness
from test_worker_plane import notif
h = Harness(Path(sys.argv[1]), confirm_wait_seconds=0)
h.asb.script = lambda t, u, _: [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="partial")]
print(h.base, flush=True)
threading.Event().wait()
"""
    tests = str(Path(__file__).resolve().parent)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([tests, os.environ.get("PYTHONPATH", "")])}
    child = subprocess.Popen([sys.executable, "-c", script, str(tmp_path)], stdout=subprocess.PIPE, text=True, env=env)
    headers = {**HEADERS, "Authorization": f"Bearer {TOKEN}", "X-Request-Id": "cut-stream"}
    try:
        url = child.stdout.readline().strip() + path
        with httpx.stream("POST", url, json=request(path, True), headers=headers, timeout=20) as response:
            assert response.status_code == 200
            assert any("partial" in line for line in response.iter_lines())
            # A second generation may begin accepting before the first one has drained.
            overlap = Harness(tmp_path)
            try:
                assert not overlap.log()
            finally:
                overlap.stop()
            child.kill()
            child.wait(timeout=15)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=15)
        child.stdout.close()
    replacement = Harness(tmp_path)
    try:
        replacement.restart()
        rows = (
            list(map(json.loads, replacement.log_path.read_text().splitlines()))
            if replacement.log_path.exists()
            else []
        )
        assert [(r["req_id"], r.get("error_code")) for r in rows if r["path"] == path] == [
            ("cut-stream", "stream_lost")
        ]
    finally:
        replacement.stop()


def test_recovery_does_not_repeat_an_already_logged_reader(tmp_path):
    from dot_bridge.stream_log import StreamLog

    path = tmp_path / "requests.jsonl"
    owner = tmp_path / "requests.jsonl.active" / "1-0"
    owner.mkdir(parents=True)
    # Two readers shared the client-supplied id. One final row reached disk before the listener died.
    for attempt in ("one", "two"):
        (owner / f"{attempt}.json").write_text(json.dumps(["shared", "chat"]))
    path.write_text(json.dumps(dict(req_id="shared", stream_attempt="one", outcome="completed")) + "\n")
    StreamLog(path)
    StreamLog(path)
    rows = list(map(json.loads, path.read_text().splitlines()))
    assert [(r["stream_attempt"], r.get("error_code")) for r in rows] == [("one", None), ("two", "stream_lost")]


def test_active_stream_marker_needs_no_replacement(tmp_path, monkeypatch):
    import os
    from unittest.mock import Mock
    from dot_bridge.stream_log import StreamLog, attempt_id

    log = StreamLog(tmp_path / "access.jsonl")
    replace = Mock(wraps=os.replace)
    monkeypatch.setattr(os, "replace", replace)
    with log.track("repeat", "responses"):
        marker = log.owner / (attempt_id.get() + ".json")
        assert json.loads(marker.read_bytes()) == ["repeat", "responses"]
        if os.name == "posix":
            assert marker.stat().st_mode & 0o777 == 0o600
    assert not marker.exists()
    assert replace.call_count == 0


def test_recovery_discards_an_unfinished_marker(tmp_path):
    from dot_bridge.stream_log import StreamLog

    path = tmp_path / "access.jsonl"
    owner = tmp_path / "access.jsonl.active" / "1-0"
    owner.mkdir(parents=True)
    (owner / "unfinished.json").write_bytes(b'["incomplete"')
    StreamLog(path)
    assert not path.exists()
    assert not owner.exists()
