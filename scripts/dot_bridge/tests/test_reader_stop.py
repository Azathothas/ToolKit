# SPDX-License-Identifier: 0BSD
"""A cut becomes a stop when the conversation moves on or nobody comes back."""

import time
from unittest.mock import Mock

import httpx
import pytest
from provider_harness import TOKEN, Harness
from test_answer_breaks import streamed_text
from test_fix22_g4 import rows
from test_fix24_turns import MODEL, PATHS, request
from test_fix32_g1 import setup_pool
from test_worker_plane import done, notif, tool_req

from dot_bridge import http_server, replay
from dot_bridge.gateway_share import CODEX

PATH = PATHS[0]
HEADERS = {"thread-id": "conversation", "turn-id": "first"}


@pytest.fixture(params=["worker", "subagent", "worker-pool", "subagent-pool"])
def gateway(tmp_path, monkeypatch, request):
    plane, _, pooled = request.param.partition("-")
    serve = http_server.GatewayServer.serve_forever
    monkeypatch.setattr(http_server.GatewayServer, "serve_forever", lambda self: serve(self, 0.02))
    monkeypatch.setattr(replay, "POLL_S", 0.05)
    monkeypatch.setattr(replay, "READER_GRACE_S", 0)
    h = Harness(tmp_path, confirm_wait_seconds=0, force_plane=plane, allow_codex_credits=plane == "subagent")
    try:
        if pooled:
            if plane == "subagent":
                h.config.update(force_plane=None, codex_models=(MODEL,))
            setup_pool(h, monkeypatch)
            if plane == "subagent":
                h.server.state.shares.set(*CODEX, 5, None)
        yield h
    finally:
        h.stop()


def delta(t, u, text):
    return notif("itemAgentMessageDelta", threadId=t, turnId=u, delta=text, itemId="m")


def cut(h):
    h.asb.script = lambda t, u, _: [delta(t, u, "writing")]
    headers = {**HEADERS, "Authorization": "Bearer " + TOKEN}
    with httpx.stream("POST", h.base + PATH, json=request(PATH, True), headers=headers, timeout=5) as reply:
        assert reply.status_code == 200, reply.read()
        deadline = time.monotonic() + 5
        for line in reply.iter_lines():
            if "writing" in line:
                break
            assert time.monotonic() < deadline
        else:
            pytest.fail("Missing partial answer")
    [turn] = h.asb.added
    return turn["thread"], turn["turn"]


def next_message(h):
    body = request(PATH, True)
    body["input"].append(dict(type="message", role="user", content="new message"))
    return h.post(PATH, body, {**HEADERS, "turn-id": "second"})


@pytest.mark.parametrize("age", [2, 20, 300])
@pytest.mark.parametrize("state", ["writing", "tool", "completed"])
def test_next_message_stops_first(gateway, state, age, monkeypatch):
    h = gateway
    if age == 2:
        # Only the successor can end a still-running producer in this case.
        monkeypatch.setattr(replay, "READER_GRACE_S", float("inf"))
    thread, turn = cut(h)
    running = state != "completed"
    pending = set()
    h.asb.listed_turns[thread] = [dict(id=turn, status="IN_PROGRESS" if running else "completed")]
    feed = h.asb.feed(thread)
    if age != 2:
        assert rows(h)[0]["status"] == 499
        clock = Mock(wraps=time)
        clock.time.side_effect = lambda: time.time() + age
        clock.monotonic.side_effect = lambda: time.monotonic() + age
    if state == "tool":
        pending.add("call")
        feed.put(tool_req(thread, turn, "call", "inspect", {"part": 0}))
    elif running:
        feed.put(delta(thread, turn, " more"))
    else:
        feed.put(done(thread, turn))
    order = []
    interrupt = h.asb.interrupt_turn

    def stop(t, turn_id=None):
        assert (t, turn_id) == (thread, turn)
        pending.clear()
        order.append("interrupt")
        return interrupt(t, turn_id)

    def start(t, u, _):
        order.append("start")
        return [delta(t, u, "next"), done(t, u)]

    h.asb.interrupt_turn, h.asb.script = stop, start
    if age != 2:
        monkeypatch.setattr(replay, "time", clock)
    reply = next_message(h)
    assert reply.status_code == 200, reply.text
    assert streamed_text(reply, PATH) == "next"
    assert order == (["interrupt", "start"] if running else ["start"])
    assert not pending and len(h.asb.added) == 2


def wait_until(check, seconds=3):
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, "The gateway never stopped the unread turn"
        time.sleep(0.02)


@pytest.mark.parametrize("restart", [False, True])
def test_unread_turn_expires_without_another_request(gateway, restart, monkeypatch):
    h = gateway
    thread, turn = cut(h)
    assert rows(h)[0]["status"] == 499
    h.asb.listed_turns[thread] = [dict(id=turn, status="IN_PROGRESS")]
    if restart:
        h.stop()
    (marker,) = (h.home / ".dot_bridge" / "replay" / "detached").glob("?" * 64)
    with replay.claim(h.home, marker.read_text(encoding="utf8"), expire=False) as receipt:
        wall, mono = receipt.data["reader_since"], receipt.data["reader_monotonic"]

    # A restart can take more than the second left before expiry. Measure from the saved disconnect.
    clock = Mock(wraps=time)
    clock.time.return_value, clock.monotonic.return_value = wall + 299, mono + 299
    with monkeypatch.context() as patch:
        patch.setattr(replay, "time", clock)
        if restart:
            h.start()
        h.server._next_sweep = 0
        wait_until(lambda: clock.monotonic.called and not h.server._reaper.is_alive())
        assert not h.asb.interrupts
        clock.time.return_value, clock.monotonic.return_value = wall + 301, mono + 301
        h.server._next_sweep = 0
        wait_until(lambda: not marker.exists())
    assert h.asb.interrupts == [turn]
    h.asb.script = lambda t, u, _: [delta(t, u, "next"), done(t, u)]
    if h.server.state.dot_pool:
        for _ in range(2):
            assert streamed_text(h.post(PATH, request(PATH, True), HEADERS), PATH) == "next"
        assert len(h.asb.added) == 2
    else:
        for _ in range(2):
            retry = h.post(PATH, request(PATH, True), HEADERS)
            assert retry.status_code == 410, retry.text
            error = retry.json()["error"]
            assert error["code"] == "reader_timeout" and "5 minutes" in error["message"]
            assert "new message" in error["message"] and retry.headers["x-should-retry"] == "false"
        assert len(h.asb.added) == 1
    before = len(h.asb.added)
    assert streamed_text(next_message(h), PATH) == "next"
    assert len(h.asb.added) == before + 1 and h.asb.interrupts == [turn]


def test_finished_turn_survives_reader_deadline(gateway, monkeypatch):
    h = gateway
    thread, turn = cut(h)
    assert rows(h)[0]["status"] == 499
    item = {"agentMessage": {"id": "m", "text": "finished"}}
    h.asb.listed_turns[thread] = [dict(id=turn, status="completed", items=[item])]
    clock = Mock(wraps=time)
    clock.time.side_effect = lambda: time.time() + 301
    clock.monotonic.side_effect = lambda: time.monotonic() + 301
    # The access row precedes release of the receipt. An overlapping pass must
    # skip an owned turn, then the background sweep must settle it unaided.
    [marker] = (h.home / ".dot_bridge" / "replay" / "detached").iterdir()
    with replay.claim(h.home, marker.read_text(encoding="utf8"), expire=False):
        monkeypatch.setattr(replay, "time", clock)
        h.server.state.expire_readers()
        assert marker.exists() and not h.asb.interrupts
    h.server._next_sweep = 0
    wait_until(lambda: not marker.exists())
    reply = h.post(PATH, request(PATH, True), HEADERS)
    assert streamed_text(reply, PATH) == "finished"
    assert not h.asb.interrupts and len(h.asb.added) == 1


def test_clock_jump_after_restart_does_not_expire_a_recent_reader(gateway, monkeypatch):
    h = gateway
    thread, turn = cut(h)
    assert rows(h)[0]["status"] == 499
    h.asb.listed_turns[thread] = [dict(id=turn, status="IN_PROGRESS")]
    # A pass skips a receipt that another one holds. Without the background sweep only the passes below look,
    # and each repeats until it has read the age, also while the old gateway still lets go of the receipt.
    monkeypatch.setattr(http_server.GatewayServer, "service_actions", lambda self: None)
    h.restart()
    ages, reader_age = [], replay.Receipt.reader_age

    def age(receipt):
        ages.append(reader_age(receipt))
        return ages[-1]

    def look():
        ages.clear()
        wait_until(lambda: h.server.state.expire_readers() or ages)

    monkeypatch.setattr(replay.Receipt, "reader_age", age)
    clock = Mock(wraps=time)
    clock.time.side_effect = lambda: time.time() + 3600
    monkeypatch.setattr(replay, "time", clock)
    look()
    assert not h.asb.interrupts
    clock.time.side_effect = lambda: time.time() - 3600
    clock.monotonic.side_effect = lambda: time.monotonic() + 301
    look()
    assert h.asb.interrupts == [turn]


@pytest.mark.parametrize("damage", [b"truncated", b"\xff"])
def test_next_message_with_damaged_marker(gateway, damage):
    h = gateway
    thread, turn = cut(h)
    assert rows(h)[0]["status"] == 499
    h.asb.listed_turns[thread] = [dict(id=turn, status="IN_PROGRESS")]
    [marker] = (h.home / ".dot_bridge" / "replay" / "detached").iterdir()
    marker.write_bytes(damage)
    h.asb.script = lambda t, u, _: [delta(t, u, "next"), done(t, u)]
    reply = next_message(h)
    assert reply.status_code == 200, reply.text
    assert streamed_text(reply, PATH) == "next"
    assert h.asb.interrupts == [turn]
    assert not marker.exists()


def test_accept_loop_never_enumerates_detached_records(tmp_path, monkeypatch):
    import threading
    from pathlib import Path

    server = Mock(closing=threading.Event(), drain_requested=None, _next_sweep=0, _reaper=None)
    server.state.mcp_lock = threading.Lock()
    server.state.mcp_ending = set()
    server.state.mcp_idle = {}
    server.state.reader_profiles = {tmp_path: None}
    monkeypatch.setattr("dot_bridge.gateway_restart.check_control", lambda server: None)
    caller = threading.current_thread()
    glob = Path.glob

    def check(path, *args, **kwargs):
        if path.name == "detached":
            assert threading.current_thread() is not caller
        return glob(path, *args, **kwargs)

    monkeypatch.setattr(Path, "glob", check)
    http_server.GatewayServer.service_actions(server)
    server._reaper.join(2)
    server.state.expire_sessions.assert_called_once()


@pytest.mark.parametrize("state", ["missing", "retired", "complete"])
def test_sweep_removes_orphan_after_interrupted_cleanup(tmp_path, state):
    root = tmp_path / ".dot_bridge" / "replay"
    marker = root / "detached" / replay._digest("binding")
    marker.parent.mkdir(parents=True)
    key = "a" * 64
    marker.write_text(key)
    if state != "missing":
        replay.Receipt(root / (key + ".json")).save(state=state, key="binding")
    connect = Mock()
    replay.expire_readers(tmp_path, connect)
    connect.assert_not_called()
    assert not marker.exists()


def test_sweep_preserves_a_successor_index(tmp_path, monkeypatch):
    root = tmp_path / ".dot_bridge" / "replay"
    marker = root / "detached" / replay._digest("binding")
    marker.parent.mkdir(parents=True)
    marker.write_text("a" * 64)
    original = replay.Receipt

    def replaced(path):
        marker.write_text("b" * 64)
        return original(path)

    monkeypatch.setattr(replay, "Receipt", replaced)
    replay.expire_readers(tmp_path, Mock())
    assert marker.read_text() == "b" * 64


@pytest.mark.parametrize("damage", ["deep", "overflow", "infinite"])
def test_bad_receipt_does_not_end_the_sweep(tmp_path, damage):
    root = tmp_path / ".dot_bridge" / "replay"
    marker = root / "detached" / replay._digest("binding")
    marker.parent.mkdir(parents=True)
    key = "a" * 64
    marker.write_text(key)
    receipt = replay.Receipt(root / (key + ".json"))
    if damage == "deep":
        receipt.path.write_text("[" * 100000)
    else:
        receipt.save(
            state="active",
            phase="admitted",
            turn_id="turn",
            abandoned=True,
            key="binding",
            reader_account="account",
            reader_since=-(10**500) if damage == "overflow" else float("-inf"),
        )
    connect = Mock()
    replay.expire_readers(tmp_path, connect)
    connect.assert_not_called()


def test_damaged_marker_does_not_disable_reader_deadline(gateway, monkeypatch):
    h = gateway
    thread, turn = cut(h)
    assert rows(h)[0]["status"] == 499
    h.asb.listed_turns[thread] = [dict(id=turn, status="IN_PROGRESS")]
    h.stop()
    [marker] = (h.home / ".dot_bridge/replay/detached").iterdir()
    marker.write_bytes(b"truncated")
    monkeypatch.setattr(replay, "READER_TIMEOUT_S", 0)
    h.start()
    h.server.state.expire_readers()
    wait_until(lambda: not marker.exists())
    assert h.asb.interrupts == [turn]


@pytest.mark.parametrize("stream", [False, True])
def test_new_turn_during_grace(gateway, monkeypatch, stream):
    h = gateway
    # Waiting out reconnect grace cannot make the handoff succeed.
    monkeypatch.setattr(replay, "READER_GRACE_S", float("inf"))
    thread, turn = cut(h)
    h.asb.listed_turns[thread] = [dict(id=turn, status="IN_PROGRESS")]
    h.asb.script = lambda t, u, _: [delta(t, u, "next"), done(t, u)]
    body = request(PATH, stream)
    if stream:
        # A replacement message has its own turn ID but the same history length.
        body["input"][0]["content"] = "different question"
    else:
        body["input"].append(dict(type="message", role="user", content="new message"))
    reply = h.post(PATH, body, {**HEADERS, "turn-id": "second"})
    assert reply.status_code == 200, reply.text
    assert (streamed_text(reply, PATH) if stream else reply.json()["output_text"]) == "next"
    assert h.asb.interrupts == [turn] and len(h.asb.added) == 2


@pytest.mark.parametrize("then", ["new message", "nobody comes"])
def test_crash_between_the_index_and_the_receipt(gateway, monkeypatch, then):
    """The gateway wrote the receipt first. After a crash before the index, a second turn ran beside the old one."""
    h = gateway
    save, crashed = replay.Receipt.save, []

    def crash(receipt, **data):
        if "reader_since" in data and not crashed:
            crashed.append(True)
            raise ConnectionAbortedError("the process ends here")
        return save(receipt, **data)

    monkeypatch.setattr(replay.Receipt, "save", crash)
    if then == "new message":
        # The regular pass completes the receipt too. The message must not depend on which of the two is first.
        monkeypatch.setattr(replay, "expire_readers", lambda *_: None)
    thread, turn = cut(h)
    wait_until(lambda: crashed, 5)
    h.asb.listed_turns[thread] = [dict(id=turn, status="IN_PROGRESS")]
    h.restart()
    folder = h.home / ".dot_bridge/replay/detached"
    # The regular pass can write the entry again at this moment. Its temporary file is no entry.
    assert len([entry for entry in folder.iterdir() if not entry.name.startswith(".")]) == 1
    assert not h.asb.interrupts
    if then == "new message":
        h.asb.script = lambda t, u, _: [delta(t, u, "next"), done(t, u)]
        reply = next_message(h)
        assert reply.status_code == 200, reply.text
        assert streamed_text(reply, PATH) == "next"
        assert h.asb.interrupts == [turn] and len(h.asb.added) == 2
    else:
        # The first pass completes the receipt and starts the clock. The next one after the deadline stops the turn.
        h.server.state.expire_readers()
        assert not h.asb.interrupts
        monkeypatch.setattr(replay, "READER_TIMEOUT_S", 0)
        # The regular pass of the server can have the receipt now. Then this call skips it, and a later pass stops it.
        wait_until(lambda: h.server.state.expire_readers() or not list(folder.iterdir()))
        assert h.asb.interrupts == [turn]


def test_an_entry_without_a_reader_to_miss_goes_away(tmp_path):
    """The turn ended before its deadline. Its receipt stays for a repeat, and its entry is not looked at for ever."""
    root = tmp_path / ".dot_bridge/replay"
    key = "a" * 64
    with replay.claim(tmp_path, key) as receipt:
        receipt.save(state="active", phase="admitted", turn_id="t", key="k", created_at=time.time(), abandoned=False)
    marker = root / "detached" / replay._digest("k")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(key)
    replay.expire_readers(tmp_path, lambda account: pytest.fail("nothing to stop"))
    assert not marker.exists() and (root / (key + ".json")).exists()


def test_a_repeat_at_another_gateway_of_the_home(gateway):
    """The first gateway kept the worker of a turn that nobody read. A repeat at the other one got 503 for ever."""
    h = gateway
    thread, turn = cut(h)
    assert rows(h)[0]["status"] == 499
    h.asb.listed_turns[thread] = [dict(id=turn, status="TURN_STATUS_IN_PROGRESS")]
    other = object.__new__(Harness)
    other.__dict__.update(h.__dict__)
    other.server, other.pools, other.config = None, [], dict(h.config)
    other.start()
    try:

        def reattach(t, **kwargs):
            assert t == thread
            kwargs["on_connected"]()
            yield delta(t, turn, "writing the end")
            yield done(t, turn)

        h.asb.attach = reattach
        for _ in range(4):
            reply = other.post(PATH, request(PATH, True), HEADERS)
            if reply.status_code == 200:
                break
            time.sleep(0.3)
        assert reply.status_code == 200, reply.text
        assert streamed_text(reply, PATH) == "writing the end"
        assert len(h.asb.added) == 1 and not h.asb.interrupts
    finally:
        other.stop()


def test_a_worker_that_stays_elsewhere_is_named(tmp_path):
    """It asks less and less often, and the user learns which process has the work."""
    with replay.claim(tmp_path, "a" * 64) as receipt:
        receipt.save(state="active", phase="admitted", turn_id="t", key="k", created_at=time.time(), abandoned=True)
        errors = [receipt.held("This worker key is held by another live process (PID 7).") for _ in range(6)]
    assert [e.retry_after for e in errors] == [2, 4, 8, 16, 32, 32]
    assert all("PID 7" in str(e) and e.code == "upstream_unavailable" for e in errors)


def test_failed_repeat_keeps_unread_turn_deadline(gateway, monkeypatch):
    from dot_bridge.provider_bridge import BindingStore

    h = gateway
    thread, turn = cut(h)
    assert rows(h)[0]["status"] == 499
    folder = h.home / ".dot_bridge" / "replay"
    (marker,) = (folder / "detached").glob("?" * 64)
    key = marker.read_text(encoding="utf-8")
    with replay.claim(h.home, key, expire=False) as receipt:
        before = receipt.data["reader_monotonic"]
    with monkeypatch.context() as missing:
        missing.setattr(BindingStore, "get", lambda *_: None)
        reply = h.post(PATH, request(PATH, True), HEADERS)
        assert reply.status_code == 503
    with replay.claim(h.home, key, expire=False) as receipt:
        assert receipt.data["reader_monotonic"] == before
    h.asb.listed_turns[thread] = [dict(id=turn, status="completed", items=[{"agentMessage": {"text": "finished"}}])]
    monkeypatch.setattr(replay, "READER_TIMEOUT_S", 0)
    wait_until(lambda: h.server.state.expire_readers() or not marker.exists())
    reply = h.post(PATH, request(PATH, True), HEADERS)
    assert streamed_text(reply, PATH) == "finished"
    assert len(h.asb.added) == 1 and not h.asb.interrupts
