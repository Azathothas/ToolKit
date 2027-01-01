# SPDX-License-Identifier: 0BSD
"""A lost worker turn blocks one conversation for a bounded time, and never for good."""

import copy
import json
import socket
import threading
import time
from unittest.mock import Mock

import httpx
import pytest
from provider_harness import ANSWER_S, TOKEN, Harness, sse_events
from test_cloud_env import EnvAsb
from test_fix32_g1 import setup_pool
from test_provider_bridge import codex_turn_script, completed, fixture, follow_up
from test_worker_plane import done, notif, tool_req

from dot_bridge import __version__, http_server, provider_bridge, replay, worker_plane
from dot_bridge.asb import RPC_METHODS
from dot_bridge.errors import (
    AsbRpcError,
    AuthError,
    BridgeError,
    ThreadNotFoundError,
    UsageLimitExceededError,
    refusal_reason,
)

PATH = "/v1/responses"
CAP = fixture("codex_turn_request.json")
IDENTITY = {"keyed": CAP["headers"], "header": {"thread-id": "conversation"}, "anonymous": {}}
MANAGED = {"x-dot-bridge-environment": "managed"}


@pytest.fixture
def h(tmp_path):
    server = Harness(tmp_path, confirm_wait_seconds=0)
    codex_turn_script(server.asb)
    try:
        yield server
    finally:
        server.stop()


def not_found(method="RESPOND_SERVER_REQUEST"):
    return ThreadNotFoundError("gone", method=RPC_METHODS[method], rpc_code="NOT_FOUND", status_code=404)


def lost(method="RESPOND_SERVER_REQUEST"):
    return AsbRpcError("no reply", method=RPC_METHODS[method], status_code=504)


def on_thread(asb, name, thread, error):
    """Fail one RPC for one thread. Every other thread stays healthy."""
    original = getattr(asb, name)

    def call(tid, *args, **kwargs):
        if tid == thread:
            raise error()
        return original(tid, *args, **kwargs)

    setattr(asb, name, call)
    return original


def vanish(asb, thread):
    for name in ("respond_server_request", "attach", "list_turns", "archive_thread", "interrupt_turn"):
        on_thread(asb, name, thread, not_found)


def answer_with(asb, text):
    asb.script = lambda t, u, _: [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta=text), done(t, u)]


def pause(h, headers, body=None):
    """Start a turn that stops at one client tool call. Return the request that answers it."""
    body = body or CAP["body"]
    call = completed(h.post(PATH, body, headers))["output"][-1]
    return follow_up(body, call, "tool result"), h.asb.added[-1]["thread"]


def output(call_id, text):
    return {"type": "custom_tool_call_output", "call_id": call_id, "output": text}


def user(text):
    return {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}


def flat(value):
    return value if isinstance(value, str) else json.dumps(value)


def threads(asb):
    return {row["thread"] for row in asb.added}


def advance(monkeypatch, h, seconds):
    """Move both clocks of the receipts and the binding clock."""
    now = time.time() + seconds
    clock = Mock(wraps=time)
    clock.time.side_effect = lambda: now
    clock.monotonic.side_effect = lambda: time.monotonic() + seconds
    monkeypatch.setattr(replay, "time", clock)
    h.server.bridge.clock = lambda: now


# --- the service lost the thread ---


@pytest.mark.parametrize("restart", [False, True], ids=["live", "restart"])
@pytest.mark.parametrize("identity", IDENTITY)
def test_lost_thread_is_rebuilt_once(h, identity, restart):
    headers = IDENTITY[identity]
    body, old = pause(h, headers)
    vanish(h.asb, old)
    answer_with(h.asb, "rebuilt")
    if restart:
        h.restart()
    replies = [h.post(PATH, body, headers) for _ in range(5)]
    assert [r.status_code for r in replies] == [200] * 5, [r.text[:200] for r in replies]
    assert all(completed(r)["output_text"] == "rebuilt" for r in replies)
    first = h.asb.added[1]
    # A repeated request without any identity is new work. All others stay on the one new thread.
    assert old != first["thread"] and (identity == "anonymous" or threads(h.asb) == {old, first["thread"]})
    assert "tool result" in flat(first["text"]) and "CAPTURE-OK" in flat(first["text"])
    # The tool ran at the client. Neither the old nor the new thread receives its result as a tool answer.
    assert not h.asb.responses and sum(a["thread"] == old for a in h.asb.added) == 1
    assert h.log(2)[1]["replay_outcome"] == "isolated_rebuild"


def test_lost_thread_on_the_subagent_plane(tmp_path):
    h = Harness(tmp_path, confirm_wait_seconds=0, force_plane="subagent", allow_codex_credits=True)
    try:
        codex_turn_script(h.asb)
        body, old = pause(h, CAP["headers"])
        vanish(h.asb, old)
        answer_with(h.asb, "rebuilt")
        for _ in range(5):
            assert completed(h.post(PATH, body, CAP["headers"]))["output_text"] == "rebuilt"
        assert len(threads(h.asb)) == 2
    finally:
        h.stop()


def test_lost_thread_stays_on_its_pool_member(h, monkeypatch):
    setup_pool(h, monkeypatch)
    headers = CAP["headers"]
    first = completed(h.post(PATH, CAP["body"], headers))["output"]
    body = follow_up(CAP["body"], first[-1], "tool result")
    body["input"][-2:-2] = first[:-1]
    old = h.asb.added[0]["thread"]
    vanish(h.asb, old)
    answer_with(h.asb, "rebuilt")
    for _ in range(3):
        assert completed(h.post(PATH, body, headers))["output_text"] == "rebuilt"
    assert len(threads(h.asb)) == 2 and len(h.asb.added) == 2


@pytest.mark.parametrize("identity", IDENTITY)
def test_not_found_without_other_evidence(h, identity):
    """Only the tool delivery says NOT_FOUND. The history of the thread names no turn."""
    headers = IDENTITY[identity]
    body, old = pause(h, headers)
    on_thread(h.asb, "respond_server_request", old, not_found)
    answer_with(h.asb, "rebuilt")
    assert completed(h.post(PATH, body, headers))["output_text"] == "rebuilt"
    assert len(threads(h.asb)) == 2
    assert completed(h.post(PATH, body, headers))["output_text"] == "rebuilt"
    assert sum(a["thread"] == old for a in h.asb.added) == 1


@pytest.mark.parametrize("restart", [False, True], ids=["live", "restart"])
@pytest.mark.parametrize("identity", IDENTITY)
def test_parallel_calls_with_one_acknowledged(h, identity, restart):
    headers = IDENTITY[identity]
    request = lambda t, u, rid: tool_req(t, u, rid, "exec", {"input": "text(1)"}, ns="local__functions")  # noqa: E731
    h.asb.script = lambda t, u, _: [request(t, u, "one"), request(t, u, "two")]
    h.asb.on_tool = lambda *args: []
    body = CAP["body"]
    for index, call in enumerate(completed(h.post(PATH, body, headers))["output"]):
        body = follow_up(body, call, f"parallel {index}")
    old = h.asb.added[0]["thread"]
    send = h.asb.respond_server_request

    def second_fails(error):
        def deliver(t, rid, **kwargs):
            if rid == "two":
                raise error()
            return send(t, rid, **kwargs)

        return deliver

    h.asb.respond_server_request = second_fails(lost)
    assert h.post(PATH, body, headers).status_code == 503
    answer_with(h.asb, "rebuilt")
    h.asb.respond_server_request = send
    vanish(h.asb, old)
    if restart:
        h.restart()
    end = time.monotonic() + 12
    while (reply := h.post(PATH, body, headers)).status_code == 503 and time.monotonic() < end:
        time.sleep(0.5)
    assert completed(reply)["output_text"] == "rebuilt"
    assert [rid for rid, _, _ in h.asb.responses] == ["one"]
    text = flat(h.asb.added[1]["text"])
    assert "parallel 0" in text and "parallel 1" in text and len(threads(h.asb)) == 2


@pytest.mark.parametrize("identity", ["keyed", "header"])
@pytest.mark.parametrize("status", ["FAILED", "INTERRUPTED"])
def test_terminal_turn_is_rebuilt(h, identity, status):
    headers = IDENTITY[identity]
    body, old = pause(h, headers)
    h.asb.listed_turns[old] = [dict(id="turn-1", status="TURN_STATUS_" + status)]
    answer_with(h.asb, "rebuilt")
    h.restart()
    assert completed(h.post(PATH, body, headers))["output_text"] == "rebuilt"
    assert len(threads(h.asb)) == 2


@pytest.mark.parametrize("error", [lost, not_found])
def test_failed_reply_after_an_accepted_result(h, error):
    """The service took the result and finished. NOT_FOUND names the closed tool request, not the thread."""
    body, _ = pause(h, IDENTITY["header"])

    def deliver(t, rid, **kwargs):
        h.asb.listed_turns[t] = [
            dict(id="turn-1", status="TURN_STATUS_COMPLETED", items=[{"agentMessage": {"text": "from items"}}])
        ]
        raise error()

    h.asb.respond_server_request = deliver
    assert completed(h.post(PATH, body, IDENTITY["header"]))["output_text"] == "from items"
    assert len(h.asb.added) == 1 and not h.asb.interrupts


@pytest.mark.parametrize("identity", ["keyed", "header"])
@pytest.mark.parametrize("name", ["add_user_message", "list_turns", "resume"])
def test_new_message_on_a_lost_thread(h, identity, name):
    headers = IDENTITY[identity]
    answer_with(h.asb, "first")
    reply = completed(h.post(PATH, CAP["body"], headers))
    old = h.asb.added[0]["thread"]
    on_thread(h.asb, name, old, not_found)
    answer_with(h.asb, "second")
    body = dict(CAP["body"], input=[*CAP["body"]["input"], *reply["output"], user("next question")])
    reply = h.post(PATH, body, {**headers, "x-codex-turn-id": "next", "turn-id": "next"})
    assert completed(reply)["output_text"] == "second"
    text = flat(h.asb.added[-1]["text"])
    assert "next question" in text
    if name == "add_user_message":
        assert "first" in text and h.asb.added[-1]["thread"] != old and len(h.asb.added) == 2


def test_failed_cleanup_does_not_block_the_rebuild(h):
    body, old = pause(h, CAP["headers"])
    vanish(h.asb, old)
    h.asb.archive_thread = Mock(side_effect=AsbRpcError("no archive", status_code=500))
    answer_with(h.asb, "rebuilt")
    for _ in range(3):
        assert completed(h.post(PATH, body, CAP["headers"]))["output_text"] == "rebuilt"
    assert len(h.asb.added) == 2


def test_failed_turn_is_reported_once_and_then_repeated(h):
    """A retry must not read the same failed turn again and again."""
    headers = CAP["headers"]

    def fail(t, u, _):
        h.asb.listed_turns[t] = [dict(id=u, status="TURN_STATUS_FAILED")]
        return [done(t, u, "TURN_STATUS_FAILED")]

    h.asb.script = fail
    assert sse_events(h.post(PATH, CAP["body"], headers).text)[-1]["type"] == "response.failed"
    answer_with(h.asb, "second turn")
    replies = [h.post(PATH, CAP["body"], headers) for _ in range(3)]
    assert all(completed(r)["output_text"] == "second turn" for r in replies)
    assert len(h.asb.added) == len(threads(h.asb)) == 2


def test_repeated_turn_failures_are_limited(h):
    headers = CAP["headers"]

    def fail(t, u, _):
        h.asb.listed_turns[t] = [dict(id=u, status="TURN_STATUS_FAILED")]
        return [done(t, u, "TURN_STATUS_FAILED")]

    h.asb.script = fail
    replies = [h.post(PATH, CAP["body"], headers) for _ in range(7)]
    assert len(h.asb.added) == 1 + provider_bridge.MAX_REBUILDS
    assert replies[-1].status_code == 409 and replies[-1].headers["x-should-retry"] == "false"


# --- the outcome stays unknown ---


@pytest.mark.parametrize("identity", IDENTITY)
def test_unknown_delivery_clears_within_the_bound(h, monkeypatch, identity):
    headers = IDENTITY[identity]
    body, old = pause(h, headers)
    on_thread(h.asb, "respond_server_request", old, lost)
    answer_with(h.asb, "rebuilt")
    first = h.post(PATH, body, headers)
    assert first.status_code == 503 and int(first.headers["Retry-After"]) > 0
    assert len(h.asb.added) == 1
    advance(monkeypatch, h, replay.MAX_UNCERTAIN_S + 1)
    for _ in range(replay.MAX_CHECKS):
        if (reply := h.post(PATH, body, headers)).status_code == 200:
            break
    assert completed(reply)["output_text"] == "rebuilt"
    assert len(threads(h.asb)) == 2 and "turn-1" in h.asb.interrupts


@pytest.mark.parametrize("identity", ["header", "anonymous"])
def test_unverified_pause_after_restart_clears_within_the_bound(h, monkeypatch, identity):
    headers = IDENTITY[identity]
    body, _ = pause(h, headers)
    monkeypatch.setattr(provider_bridge, "PAUSE_WAIT_S", 0.2)
    answer_with(h.asb, "rebuilt")
    h.restart()
    assert h.post(PATH, body, headers).status_code == 503
    advance(monkeypatch, h, replay.MAX_UNCERTAIN_S + 1)
    assert completed(h.post(PATH, body, headers))["output_text"] == "rebuilt"
    assert len(threads(h.asb)) == 2


def test_running_turn_without_progress_is_bounded(h, monkeypatch):
    """The service confirms the turn, but no result, call or output ever arrives."""
    headers = CAP["headers"]
    body, old = pause(h, headers)
    on_thread(h.asb, "respond_server_request", old, lost)
    h.asb.listed_turns[old] = [dict(id="turn-1", status="TURN_STATUS_IN_PROGRESS")]
    answer_with(h.asb, "rebuilt")
    assert h.post(PATH, body, headers).status_code == 503
    start, elapsed = time.monotonic(), [0.0]
    clock = Mock(wraps=time)
    clock.monotonic.side_effect = lambda: start + elapsed[0]
    clock.sleep.side_effect = lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds)
    monkeypatch.setattr(provider_bridge, "time", clock)
    advance(monkeypatch, h, replay.MAX_UNCERTAIN_S + 1)
    assert h.post(PATH, body, headers).status_code == 503 and len(h.asb.added) == 1
    advance(monkeypatch, h, replay.MAX_OUTAGE_S + 1)
    assert completed(h.post(PATH, body, headers))["output_text"] == "rebuilt"
    assert len(threads(h.asb)) == 2 and "turn-1" in h.asb.interrupts


def test_lost_rebuild_submission_is_not_final(h, monkeypatch):
    """Field case: the tool delivery failed, then the submission of the rebuild lost its reply too."""
    headers = CAP["headers"]
    body, old = pause(h, headers)
    vanish(h.asb, old)
    send = h.asb.add_user_message
    h.asb.add_user_message = Mock(side_effect=lambda *a, **kw: (_ for _ in ()).throw(lost("ADD_USER_MESSAGE")))
    assert h.post(PATH, body, headers).status_code >= 500
    h.asb.add_user_message = send
    answer_with(h.asb, "rebuilt")
    advance(monkeypatch, h, replay.MAX_UNCERTAIN_S + 1)
    assert completed(h.post(PATH, body, headers))["output_text"] == "rebuilt"
    assert len(h.asb.added) == 2


def test_rebuilds_are_limited(h, monkeypatch):
    headers = CAP["headers"]
    body, old = pause(h, headers)
    vanish(h.asb, old)
    h.asb.add_user_message = Mock(side_effect=lambda *a, **kw: (_ for _ in ()).throw(lost("ADD_USER_MESSAGE")))
    statuses = []
    for step in range(8):
        advance(monkeypatch, h, (replay.MAX_UNCERTAIN_S + 1) * step)
        reply = h.post(PATH, body, headers)
        statuses.append(reply.status_code)
    assert h.asb.add_user_message.call_count == 3
    assert statuses[-2:] == [409, 409] and reply.headers["x-should-retry"] == "false"
    assert h.log(9)[-1]["reason"] == "rebuild_limit"
    # The next message of the user starts from the history.
    h.asb.add_user_message = type(h.asb).add_user_message.__get__(h.asb)
    answer_with(h.asb, "continued")
    body["input"].append(user("go on"))
    reply = h.post(PATH, body, {**headers, "x-codex-turn-id": "next", "turn-id": "next"})
    assert completed(reply)["output_text"] == "continued"


def test_outage_cap_ends_with_the_outage(h, monkeypatch):
    headers = CAP["headers"]
    body, old = pause(h, headers)
    read = h.asb.list_turns

    def offline(*args, **kwargs):
        raise AsbRpcError("offline") from ConnectionRefusedError()

    send = h.asb.respond_server_request
    h.asb.list_turns = h.asb.respond_server_request = offline
    body["stream"] = False
    assert h.post(PATH, body, headers).status_code == 503
    assert h.post(PATH, body, headers).status_code == 503
    advance(monkeypatch, h, replay.MAX_OUTAGE_S + 60)
    assert h.post(PATH, body, headers).status_code == 409
    h.asb.list_turns, h.asb.respond_server_request = read, send
    h.asb.listed_turns[old] = [
        dict(id="turn-1", status="TURN_STATUS_COMPLETED", items=[{"agentMessage": {"text": "from items"}}])
    ]
    assert h.post(PATH, body, headers).json()["output_text"] == "from items"
    assert len(h.asb.added) == 1


@pytest.mark.parametrize("status", ["IN_PROGRESS", None])
def test_new_message_after_a_disconnect_stops_the_old_turn(h, monkeypatch, status):
    """The client left during a turn, and nobody can show how that turn ended."""
    # The old reader never gives up by itself. Only the new message can end it.
    monkeypatch.setattr(replay, "READER_GRACE_S", 24 * 60 * 60)
    h.asb.script = lambda t, u, _: []
    raw = json.dumps(CAP["body"]).encode()
    head = "".join(f"{k}: {v}\r\n" for k, v in {**CAP["headers"], "Authorization": f"Bearer {TOKEN}"}.items())
    with socket.create_connection(h.server.server_address[:2]) as client:
        client.sendall(f"POST {PATH} HTTP/1.1\r\nHost: 127.0.0.1\r\n{head}Content-Length: {len(raw)}\r\n\r\n".encode())
        client.sendall(raw)
        client.recv(64)
        while not h.asb.added:
            time.sleep(0.01)
    old = h.asb.added[0]["thread"]
    (reader,) = (stream for (home, _), stream in replay._streams.items() if home == h.home.resolve())
    if status:
        h.asb.listed_turns[old] = [dict(id="turn-1", status="TURN_STATUS_" + status)]
    answer_with(h.asb, "next")
    body = dict(CAP["body"], input=[*CAP["body"]["input"], user("next question")])
    headers = {**CAP["headers"], "x-codex-turn-id": "next", "turn-id": "next"}
    end = time.monotonic() + ANSWER_S
    # On a slow disk the stop can outlast its own limit. The gateway then says when to ask again, as clients do.
    while (reply := h.post(PATH, body, headers)).status_code == 503 and time.monotonic() < end:
        assert len(h.asb.added) == 1
        time.sleep(int(reply.headers["retry-after"]))
    assert reply.status_code == 200, reply.text
    assert completed(reply)["output_text"] == "next"
    assert reader.given_up  # Without that the answer comes too, but only after several refusals.
    assert len(h.asb.added) == 2
    assert h.asb.added[-1]["thread"] != old and "turn-1" in h.asb.interrupts


@pytest.mark.parametrize("damage", ["damaged", "null", "[]", pytest.param("[" * 2000, id="truncated-array")])
def test_missing_binding_record(h, monkeypatch, damage):
    headers = CAP["headers"]
    body, old = pause(h, headers)
    on_thread(h.asb, "respond_server_request", old, lost)
    assert h.post(PATH, body, headers).status_code == 503
    h.stop()
    for path in (h.home / ".dot_bridge" / "bindings").glob("*.json"):
        path.write_text(damage)
    h.start()
    answer_with(h.asb, "rebuilt")
    assert h.post(PATH, body, headers).status_code == 503
    advance(monkeypatch, h, replay.MAX_UNCERTAIN_S + 1)
    assert completed(h.post(PATH, body, headers))["output_text"] == "rebuilt"
    assert len(threads(h.asb)) == 2


def test_other_conversations_and_restart_are_not_blocked(h, monkeypatch):
    body, old = pause(h, CAP["headers"])
    on_thread(h.asb, "respond_server_request", old, lost)
    assert h.post(PATH, body, CAP["headers"]).status_code == 503
    answer_with(h.asb, "other")
    for restart in (False, True):
        if restart:
            h.restart()
        reply = h.post(PATH, CAP["body"], {"thread-id": f"other-{restart}"})
        assert completed(reply)["output_text"] == "other"


# --- a rebuild is impossible ---


def test_no_history_is_one_final_refusal(h):
    body = dict(CAP["body"], stream=False, store=True)
    first = h.post(PATH, body, IDENTITY["header"]).json()
    call = first["output"][-1]
    vanish(h.asb, h.asb.added[0]["thread"])
    answer_with(h.asb, "rebuilt")
    short = dict(body, previous_response_id=first["id"], input=[output(call["call_id"], "tool result")])
    for _ in range(5):
        reply = h.post(PATH, short, IDENTITY["header"])
        assert 400 <= reply.status_code < 500 and reply.headers["x-should-retry"] == "false", reply.text
        assert "full conversation" in reply.json()["error"]["message"]
    assert h.log(6)[1]["reason"] == "no_history" and len(h.asb.added) == 1
    full = follow_up(body, call, "tool result")
    assert h.post(PATH, full, IDENTITY["header"]).json()["output_text"] == "rebuilt"


def test_worker_environment_is_never_rebuilt(h, monkeypatch):
    from dot_bridge.cloud_env import EnvironmentSpec

    body, old = pause(h, CAP["headers"])
    on_thread(h.asb, "respond_server_request", old, lost)
    assert h.post(PATH, body, CAP["headers"]).status_code == 503
    monkeypatch.setattr(h.server.bridge, "environment_for", lambda req: EnvironmentSpec("managed"))
    advance(monkeypatch, h, replay.MAX_UNCERTAIN_S + 1)
    for _ in range(3):
        reply = h.post(PATH, body, CAP["headers"])
    assert reply.status_code == 409 and reply.headers["x-should-retry"] == "false"
    assert h.log(5)[-1]["reason"] == "environment_effects" and len(h.asb.added) == 1


@pytest.mark.parametrize("code", ["turn_finished", "thread_not_found", "conversation_conflict"])
def test_lost_turn_codes_are_final(code):
    for status in (http_server._status_for(BridgeError("x", code=code)), http_server._failure_status(code)):
        assert status in (404, 409)


# --- local refusals after a healthy pause ---


@pytest.mark.parametrize("restart", [False, True], ids=["live", "restart"])
@pytest.mark.parametrize("identity", IDENTITY)
def test_later_output_of_an_answered_call(h, identity, restart):
    """A background cell reports again under the ID of its first call while another call waits."""
    headers = IDENTITY[identity]
    request = lambda t, u, rid: tool_req(t, u, rid, "exec", {"input": rid}, ns="local__functions")  # noqa: E731
    h.asb.script = lambda t, u, _: [request(t, u, "cell")]
    h.asb.on_tool = lambda t, u, rid, *_: [request(t, u, "wait")] if rid == "cell" else [done(t, u)]
    body, thread = pause(h, headers)
    first = body["input"][-1]["call_id"]
    wait = completed(h.post(PATH, body, headers))["output"][-1]
    body = follow_up(body, wait, "still running")
    body["input"] += [output(first, "cell says 1"), output(first, "cell says 2"), output(wait["call_id"], "wait note")]
    if restart:
        attach = h.asb.attach

        def pending(t, **kwargs):
            yield request(t, "turn-1", "wait")
            yield from attach(t, **kwargs)

        h.asb.attach = pending
        h.restart()
    reply = h.post(PATH, body, headers)
    assert completed(reply)["status"] == "completed", reply.text
    assert [rid for rid, _, _ in h.asb.responses] == ["cell", "wait"]
    text = h.asb.responses[-1][2]
    assert text.startswith("still running") and "cell says 1" in text and "cell says 2" in text and "wait note" in text
    assert threads(h.asb) == {thread}


@pytest.mark.parametrize("identity", ["keyed", "header"])
@pytest.mark.parametrize("restart", [False, True], ids=["live", "restart"])
def test_later_output_after_the_turn(h, identity, restart):
    headers = IDENTITY[identity]
    body, thread = pause(h, headers)
    first = body["input"][-1]["call_id"]
    reply = completed(h.post(PATH, body, headers))
    if restart:
        h.restart()
    answer_with(h.asb, "noted")
    body["input"] += [*reply["output"], output(first, "cell ended"), user("next")]
    reply = h.post(PATH, body, {**headers, "x-codex-turn-id": "next", "turn-id": "next"})
    assert completed(reply)["output_text"] == "noted"
    assert "cell ended" in flat(h.asb.added[-1]["text"]) and threads(h.asb) == {thread}


def test_import_with_several_outputs_of_one_call(h):
    answer_with(h.asb, "imported")
    call = dict(type="custom_tool_call", call_id="elsewhere", name="exec", input="text(1)")
    body = copy.deepcopy(CAP["body"])
    body["input"] += [call, output("elsewhere", "one"), output("elsewhere", "two"), user("go on")]
    assert completed(h.post(PATH, body, IDENTITY["header"]))["output_text"] == "imported"
    assert "two" in flat(h.asb.added[-1]["text"])


@pytest.mark.parametrize("restart", [False, True], ids=["live", "restart"])
@pytest.mark.parametrize("identity", IDENTITY)
def test_edited_history_during_a_pause(h, identity, restart):
    """The user stops the turn, goes back, and sends other work. Old results stay in the history."""
    headers = IDENTITY[identity]
    request = lambda t, u, rid: tool_req(t, u, rid, "exec", {"input": rid}, ns="local__functions")  # noqa: E731
    h.asb.script = lambda t, u, _: [request(t, u, "first")]
    h.asb.on_tool = lambda t, u, rid, *_: [request(t, u, "second")]
    body, old = pause(h, headers)
    completed(h.post(PATH, body, headers))
    edited = copy.deepcopy(body)
    edited["input"][0] = user("summary of the earlier work")
    edited["input"].append(user("do this instead"))
    answer_with(h.asb, "edited")
    if restart:
        h.restart()
    for _ in range(2):
        reply = h.post(PATH, edited, {**headers, "x-codex-turn-id": "next", "turn-id": "next"} if headers else {})
        assert completed(reply)["output_text"] == "edited"
    assert old not in {a["thread"] for a in h.asb.added[1:]}
    assert identity == "anonymous" or old in h.asb.archived


def test_new_model_with_a_new_message(h):
    headers = IDENTITY["header"]
    body, old = pause(h, headers)
    changed = dict(body, model="gpt-6.2-sol")
    assert h.post(PATH, changed, headers).status_code == 409
    answer_with(h.asb, "other model")
    changed["input"] = [*body["input"], user("use this model")]
    assert completed(h.post(PATH, changed, headers))["output_text"] == "other model"
    assert "tool result" in flat(h.asb.added[-1]["text"]) and h.asb.added[-1]["model"] == "gpt-6.2-sol"


def test_receipt_lock_of_another_request_is_retryable(h, monkeypatch):
    from filelock import FileLock

    real = replay.FileLock

    class Quick(real):
        def acquire(self, timeout=None, **kwargs):
            return super().acquire(timeout=0.05, **kwargs)

    monkeypatch.setattr(replay, "FileLock", Quick)
    keys = []
    claim = replay.claim
    monkeypatch.setattr(replay, "claim", lambda home, key, **kw: (keys.append(key), claim(home, key, **kw))[1])
    answer_with(h.asb, "ok")
    assert h.post(PATH, CAP["body"], CAP["headers"]).status_code == 200
    with FileLock(str(h.home / ".dot_bridge" / "replay" / (keys[0][:3] + ".lock"))):
        reply = h.post(PATH, CAP["body"], CAP["headers"])
    assert reply.status_code == 503 and int(reply.headers["Retry-After"]) > 0
    assert h.log(2)[-1]["reason"] == "receipt_lock"
    assert h.post(PATH, CAP["body"], CAP["headers"]).status_code == 200


# --- one closed call of a batch ---


def request(thread, turn, rid):
    return tool_req(thread, turn, rid, "exec", {"input": rid}, ns="local__functions")


def show_open_calls(asb, thread, *rids):
    """Every new Attach shows the tool calls that still wait, as the service does."""
    attach = asb.attach
    answered = lambda: {rid for rid, _, _ in asb.responses}  # noqa: E731

    def replay_open(t, **kwargs):
        if t == thread:
            yield from [request(t, "turn-1", rid) for rid in rids if rid not in answered()]
        yield from attach(t, **kwargs)

    asb.attach = replay_open


def post_within(h, body, headers, seconds=10):
    """Return status and events. A stream that outlives `seconds` fails the test."""
    end = time.monotonic() + seconds
    lines = []
    auth = {"Authorization": f"Bearer {TOKEN}", **headers}
    with httpx.stream("POST", h.base + PATH, json=body, headers=auth, timeout=15) as reply:
        for line in reply.iter_lines():
            lines.append(line)
            assert time.monotonic() < end, "The stream never ends."
    return reply.status_code, sse_events("\n".join(lines))


@pytest.mark.parametrize("plane", ["worker", "subagent"])
@pytest.mark.parametrize("identity", ["header", "anonymous"])
@pytest.mark.parametrize("first", ["reply_lost", "not_found"])
def test_closed_call_does_not_hide_the_open_calls(tmp_path, plane, identity, first):
    """NOT_FOUND names one tool request. The service still waits for the other call of the batch."""
    h = Harness(tmp_path, confirm_wait_seconds=0, force_plane=plane, allow_codex_credits=plane == "subagent")
    headers = IDENTITY[identity]
    try:
        h.asb.script = lambda t, u, _: [request(t, u, "one"), request(t, u, "two")]
        h.asb.on_tool = lambda t, u, rid, *_: (
            [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="both"), done(t, u)] if rid == "two" else []
        )
        body = CAP["body"]
        for index, call in enumerate(completed(h.post(PATH, body, headers))["output"]):
            body = follow_up(body, call, f"parallel {index}")
        old = h.asb.added[0]["thread"]
        h.asb.listed_turns[old] = [dict(id="turn-1", status="TURN_STATUS_IN_PROGRESS")]
        send, sent = h.asb.respond_server_request, []

        def deliver(t, rid, **kwargs):
            sent.append(rid)
            if rid == "one":
                if first == "reply_lost" and sent.count("one") == 1:
                    raise lost()
                raise not_found()
            return send(t, rid, **kwargs)

        h.asb.respond_server_request = deliver
        show_open_calls(h.asb, old, "two")
        status, events = post_within(h, body, headers)
        if first == "reply_lost":
            assert status == 503
            status, events = post_within(h, body, headers)
        assert status == 200 and events[-1]["response"]["output_text"] == "both"
        assert sent.count("two") == 1 and [text for _, _, text in h.asb.responses] == ["parallel 1"]
        assert threads(h.asb) == {old} and not h.asb.interrupts
    finally:
        h.stop()


def test_closed_call_that_stays_open_is_bounded(h, monkeypatch):
    """The service answers NOT_FOUND, yet it keeps showing the same call."""
    headers = IDENTITY["header"]
    body, old = pause(h, headers)
    h.asb.listed_turns[old] = [dict(id="turn-1", status="TURN_STATUS_IN_PROGRESS")]
    on_thread(h.asb, "respond_server_request", old, not_found)
    show_open_calls(h.asb, old, "r1")
    answer_with(h.asb, "rebuilt")
    assert post_within(h, body, headers)[0] == 503
    assert h.log(2)[-1]["reason"] == "tool_delivery_unknown" and len(h.asb.added) == 1
    advance(monkeypatch, h, replay.MAX_UNCERTAIN_S + 1)
    assert completed(h.post(PATH, body, headers))["output_text"] == "rebuilt"
    assert len(threads(h.asb)) == 2 and "turn-1" in h.asb.interrupts


def test_silent_turn_after_a_closed_call_is_bounded(h, monkeypatch):
    """The service lists the turn as running, but it never shows anything again."""
    headers = IDENTITY["header"]
    body, old = pause(h, headers)
    h.asb.listed_turns[old] = [dict(id="turn-1", status="TURN_STATUS_IN_PROGRESS")]
    on_thread(h.asb, "respond_server_request", old, not_found)
    monkeypatch.setattr(replay, "MAX_OUTAGE_S", 1)
    status, events = post_within(h, body, headers)
    assert status == 200 and events[-1]["type"] == "response.failed"
    assert h.log(2)[-1]["error_code"] == "turn_stalled" and "turn-1" in h.asb.interrupts
    answer_with(h.asb, "rebuilt")
    assert completed(h.post(PATH, body, headers))["output_text"] == "rebuilt"
    assert len(threads(h.asb)) == 2


def test_silent_turn_after_a_closed_call_can_finish(h):
    headers = IDENTITY["header"]
    body, old = pause(h, headers)
    h.asb.listed_turns[old] = [dict(id="turn-1", status="TURN_STATUS_IN_PROGRESS")]
    on_thread(h.asb, "respond_server_request", old, not_found)

    def finish():
        for event in (notif("itemAgentMessageDelta", threadId=old, turnId="turn-1", delta="late"), done(old, "turn-1")):
            h.asb.feed(old).put(event)

    timer = threading.Timer(4, finish)
    timer.start()
    try:
        assert completed(h.post(PATH, body, headers))["output_text"] == "late"
    finally:
        timer.cancel()
    assert len(h.asb.added) == 1 and not h.asb.interrupts


@pytest.mark.parametrize("rid", ["two", "two-again"])
def test_open_call_that_shows_late_gets_its_result(h, rid):
    """The new Attach shows the open call only after the wait. The client must not run the tool again."""
    headers = IDENTITY["header"]
    h.asb.script = lambda t, u, _: [request(t, u, "one"), request(t, u, "two")]
    h.asb.on_tool = lambda t, u, answered, *_: (
        [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="both"), done(t, u)] if answered == rid else []
    )
    body = CAP["body"]
    for index, call in enumerate(completed(h.post(PATH, body, headers))["output"]):
        body = follow_up(body, call, f"parallel {index}")
    old = h.asb.added[0]["thread"]
    h.asb.listed_turns[old] = [dict(id="turn-1", status="TURN_STATUS_IN_PROGRESS")]
    send = h.asb.respond_server_request

    def deliver(t, request_id, **kwargs):
        if request_id == "one":
            raise not_found()
        return send(t, request_id, **kwargs)

    h.asb.respond_server_request = deliver
    late = request(old, "turn-1", rid)
    late["result"]["serverRequest"]["itemToolCall"]["params"]["callId"] = "c-two"
    timer = threading.Timer(provider_bridge.ATTACH_WAIT_S + 1.5, lambda: h.asb.feed(old).put(late))
    timer.start()
    try:
        status, events = post_within(h, body, headers)
    finally:
        timer.cancel()
    assert status == 200 and events[-1]["response"]["output_text"] == "both"
    assert [(r, text) for r, _, text in h.asb.responses] == [(rid, "parallel 1")]
    assert threads(h.asb) == {old} and not h.asb.interrupts


def batch_with_closed_call(h, headers, names, last, refuse=lambda rid: None):
    """A pause on parallel calls. The service has closed the first one and still waits for the others."""
    h.asb.script = lambda t, u, _: [request(t, u, name) for name in names]
    h.asb.on_tool = lambda t, u, rid, *_: (
        [notif("itemAgentMessageDelta", threadId=t, turnId=u, delta="all"), done(t, u)] if rid == last else []
    )
    body = CAP["body"]
    for index, call in enumerate(completed(h.post(PATH, body, headers))["output"]):
        body = follow_up(body, call, f"parallel {index}")
    old = h.asb.added[0]["thread"]
    h.asb.listed_turns[old] = [dict(id="turn-1", status="TURN_STATUS_IN_PROGRESS")]
    send = h.asb.respond_server_request

    def deliver(t, rid, **kwargs):
        if rid == names[0]:
            raise not_found()
        if error := refuse(rid):
            raise error
        return send(t, rid, **kwargs)

    h.asb.respond_server_request = deliver
    return body, old


@pytest.mark.parametrize("rid", ["three", "three-again"])
def test_open_call_that_shows_after_another_gets_its_result(h, rid):
    """The new Attach shows one open call at once and the other one after the wait for a batch."""
    headers = IDENTITY["header"]
    body, old = batch_with_closed_call(h, headers, ["one", "two", "three"], rid)
    late = request(old, "turn-1", rid)
    late["result"]["serverRequest"]["itemToolCall"]["params"]["callId"] = "c-three"
    send = h.asb.respond_server_request

    def deliver(t, request_id, **kwargs):
        reply = send(t, request_id, **kwargs)
        if request_id == "two":
            timer.start()
        return reply

    timer = threading.Timer(0.5, lambda: h.asb.feed(old).put(late))
    h.asb.respond_server_request = deliver
    show_open_calls(h.asb, old, "two")
    try:
        status, events = post_within(h, body, headers)
    finally:
        timer.cancel()
    assert status == 200 and events[-1]["response"]["output_text"] == "all"
    assert [(r, ok, text) for r, ok, text in h.asb.responses] == [
        ("two", True, "parallel 1"),
        (rid, True, "parallel 2"),
    ]
    assert threads(h.asb) == {old} and not h.asb.interrupts


@pytest.mark.parametrize(("error", "status"), [(UsageLimitExceededError, 429), (AuthError, 401)])
def test_refusal_of_an_open_call_keeps_its_own_error(h, error, status):
    """The account refuses the second delivery. This is no unknown outcome."""
    headers, refusals = IDENTITY["header"], [error("no")]
    body, old = batch_with_closed_call(
        h, headers, ["one", "two"], "two", lambda rid: refusals.pop() if refusals else None
    )
    show_open_calls(h.asb, old, "two")
    assert post_within(h, body, headers)[0] == status
    code, events = post_within(h, body, headers)
    assert code == 200 and events[-1]["response"]["output_text"] == "all"
    assert [text for _, _, text in h.asb.responses] == ["parallel 1"] and threads(h.asb) == {old}


def silence_after_output(monkeypatch, feed, thread, *, after_replay, last_event):
    """Act on the replay boundary. Spend the silence budget after the stream consumes the selected event."""
    monkeypatch.setattr(provider_bridge, "ATTACH_WAIT_S", 0)
    events = provider_bridge.Exchange._events
    clock = Mock(wraps=time)
    monkeypatch.setattr(provider_bridge, "time", clock)
    expired = False
    observed = []

    def read(exchange, timeout):
        nonlocal expired
        if expired:
            # Only a turn that survived the silence can read this completion.
            feed.put(done(thread, "turn-1"))
        for event in events(exchange, timeout):
            yield event
            kind = event.kind if event.type == "signal" else event.type
            observed.append(kind)
            if kind == provider_bridge.REPLAY_END and after_replay:
                after_replay()
            if kind == last_event:
                clock.monotonic.side_effect = lambda: time.monotonic() + replay.MAX_OUTAGE_S + 1
                expired = True
                return

    monkeypatch.setattr(provider_bridge.Exchange, "_events", read)
    return observed


def test_repeated_reasoning_does_not_prove_that_the_turn_goes_on(h, monkeypatch):
    """The first Attach ends. The next one repeats the reasoning of a dead turn."""
    headers = IDENTITY["header"]
    body, old = pause(h, headers)
    h.asb.listed_turns[old] = [dict(id="turn-1", status="TURN_STATUS_IN_PROGRESS")]
    on_thread(h.asb, "respond_server_request", old, not_found)
    reasoning = notif("itemReasoningSummaryTextDelta", threadId=old, turnId="turn-1", delta="thinking")
    attach, seen = h.asb.attach, []

    def repeat(t, **kwargs):
        if t == old:
            seen.append(t)
            if len(seen) > 1:
                yield reasoning
        yield from attach(t, **kwargs)

    h.asb.attach = repeat
    feed = h.asb.feed(old)
    observed = silence_after_output(
        monkeypatch, feed, old, after_replay=lambda: feed.put(None), last_event="reasoning_delta"
    )
    status, events = post_within(h, body, headers)
    assert observed.index(provider_bridge.REPLAY_END) < observed.index("reasoning_delta")
    assert status == 200 and len(seen) > 1
    assert events[-1]["type"] == "response.failed" and "turn-1" in h.asb.interrupts


@pytest.mark.parametrize("shown", ["before", "after"])
def test_only_new_output_proves_that_the_turn_goes_on(h, monkeypatch, shown):
    """An Attach first repeats what the turn already showed. A turn that shows more may be silent for long."""
    headers = IDENTITY["header"]
    body, old = pause(h, headers)
    h.asb.listed_turns[old] = [dict(id="turn-1", status="TURN_STATUS_IN_PROGRESS")]
    on_thread(h.asb, "respond_server_request", old, not_found)
    text = notif("itemAgentMessageDelta", threadId=old, turnId="turn-1", delta="working")
    if shown == "before":
        attach = h.asb.attach

        def repeat(t, **kwargs):
            if t == old:
                yield text
            yield from attach(t, **kwargs)

        h.asb.attach = repeat
        # The reader can queue the replay before its pump has converted the text.
        queued = threading.Event()
        emit = worker_plane.AsbTurnDriver._emit

        def emit_in_order(driver, event):
            if event.kind == provider_bridge.REPLAY_END:
                assert queued.wait(10), "The replay never supplied the text."
            emit(driver, event)
            if event.type == "text_delta":
                queued.set()

        monkeypatch.setattr(worker_plane.AsbTurnDriver, "_emit", emit_in_order)
    feed = h.asb.feed(old)
    replay_end = provider_bridge.REPLAY_END
    observed = silence_after_output(
        monkeypatch,
        feed,
        old,
        after_replay=(lambda: feed.put(text)) if shown == "after" else None,
        last_event="text_delta" if shown == "after" else replay_end,
    )
    status, events = post_within(h, body, headers)
    assert (observed.index("text_delta") < observed.index(replay_end)) == (shown == "before")
    assert status == 200
    if shown == "after":
        assert events[-1]["response"]["output_text"] == "working" and not h.asb.interrupts
    else:
        assert events[-1]["type"] == "response.failed" and "turn-1" in h.asb.interrupts


def test_late_call_that_takes_no_result_ends_the_stream(h):
    """The call shows late, and the service refuses its result. The repeat starts a new worker."""
    headers = IDENTITY["header"]
    body, old = pause(h, headers)
    h.asb.listed_turns[old] = [dict(id="turn-1", status="TURN_STATUS_IN_PROGRESS")]
    on_thread(h.asb, "respond_server_request", old, not_found)
    timer = threading.Timer(
        provider_bridge.ATTACH_WAIT_S + 1.5, lambda: h.asb.feed(old).put(request(old, "turn-1", "r1"))
    )
    timer.start()
    try:
        status, events = post_within(h, body, headers)
    finally:
        timer.cancel()
    assert status == 200 and events[-1]["type"] == "response.failed" and "turn-1" in h.asb.interrupts
    answer_with(h.asb, "rebuilt")
    assert completed(h.post(PATH, body, headers))["output_text"] == "rebuilt"
    assert len(threads(h.asb)) == 2


# --- turns in a worker environment ---


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    # Other test runs on this machine use the same thread IDs.
    monkeypatch.setattr(worker_plane, "_registry_directory", lambda: tmp_path / "registries")
    server = Harness(tmp_path, confirm_wait_seconds=0, allow_environment_header=True)
    server.asb = EnvAsb()
    try:
        yield server
    finally:
        server.stop()


def turn_headers(turn, environment="managed"):
    return {**CAP["headers"], "x-codex-turn-id": turn, "turn-id": turn, "x-dot-bridge-environment": environment}


def on_new_worker(h, body, headers):
    """The account has one container slot. The janitor frees it after the old container stopped."""
    reply = h.post(PATH, body, headers)
    if reply.status_code == 429:
        assert "cloud_env_busy" in reply.text and int(reply.headers["Retry-After"]) > 0
        h.pools[-1].janitor_pass()
        reply = h.post(PATH, body, headers)
    return completed(reply)["output_text"]


def start_and_leave(h, headers):
    raw = json.dumps(CAP["body"]).encode()
    head = "".join(f"{k}: {v}\r\n" for k, v in {**headers, "Authorization": f"Bearer {TOKEN}"}.items())
    with socket.create_connection(h.server.server_address[:2]) as client:
        client.sendall(f"POST {PATH} HTTP/1.1\r\nHost: 127.0.0.1\r\n{head}Content-Length: {len(raw)}\r\n\r\n".encode())
        client.sendall(raw)
        client.recv(64)
        while not h.asb.added:
            time.sleep(0.01)
    return h.asb.added[0]["thread"]


@pytest.mark.parametrize("environment", ["none", "managed"])
@pytest.mark.parametrize(("status", "bound"), [("IN_PROGRESS", "MAX_OUTAGE_S"), (None, "MAX_OUTAGE_S")])
def test_abandoned_environment_turn_is_never_replaced_unseen(env, environment, status, bound):
    """The old turn can run commands. The environment of the next message says nothing about it."""
    h, bound = env, getattr(replay, bound)
    h.asb.script = lambda t, u, _: []
    old = start_and_leave(h, turn_headers("first"))
    if status:
        h.asb.listed_turns[old] = [dict(id="turn-1", status="TURN_STATUS_" + status)]
    answer_with(h.asb, "next")
    body = dict(CAP["body"], input=[*CAP["body"]["input"], user("next question")])
    headers = turn_headers("next", environment)
    assert h.post(PATH, body, headers).status_code == 503

    def pass_time(seconds):
        # This wait lives in one process. It runs on the monotonic clock of the binding that took over.
        (binding,) = (b for st in h.server.bridge._states.values() for b in st.store.known() if b.orphan)
        binding.orphan_since -= seconds

    pass_time(bound - 5)
    assert h.post(PATH, body, headers).status_code == 503
    pass_time(10)
    reply = h.post(PATH, body, headers)
    assert reply.status_code == 409 and reply.headers["x-should-retry"] == "false"
    # The refusal also ends the request that lost its client. Its row can come before or after this one.
    refusal = next(row for row in h.log(4) if row["status"] == 409)
    text = reply.json()["error"]["message"]
    assert refusal["reason"] == "recovery_wait_expired"
    assert ("still runs" in text) == bool(status)
    assert ("Check them" if status else "could not verify") in text
    # A missing listing cannot prove that the disconnected environment stopped writing.
    assert h.post(PATH, body, headers).status_code == 409
    assert len(h.asb.added) == 1 and not h.asb.interrupts
    h.asb.listed_turns[old] = [dict(id="turn-1", status="TURN_STATUS_INTERRUPTED")]
    assert on_new_worker(h, body, headers) == "next"
    assert len(h.asb.added) == 2
    # The request that lost its client has its own row.
    assert 499 in [row["status"] for row in h.log(6)]


def test_lost_environment_worker_is_refused_once(env):
    h = env
    answer_with(h.asb, "first")
    first = completed(h.post(PATH, CAP["body"], turn_headers("first")))
    old = h.asb.added[0]["thread"]
    on_thread(h.asb, "add_user_message", old, not_found)
    answer_with(h.asb, "next")
    body = dict(CAP["body"], input=[*CAP["body"]["input"], *first["output"], user("next question")])
    reply = h.post(PATH, body, turn_headers("next"))
    message = reply.json()["error"]["message"]
    assert reply.status_code == 409 and "worker of this conversation is gone" in message, message
    assert "earlier turn" not in message
    assert on_new_worker(h, body, turn_headers("next")) == "next"
    assert len(threads(h.asb)) == 2


@pytest.mark.parametrize("repeat", ["managed", "none"])
def test_unanswered_environment_submission_is_not_repeated(env, repeat):
    """Nobody knows whether the commands run. Only another message may start a second worker."""
    h = env
    send = h.asb.add_user_message

    def accepted_without_a_reply(*args, **kwargs):
        send(*args, **kwargs)
        raise lost("ADD_USER_MESSAGE")

    h.asb.add_user_message = accepted_without_a_reply
    headers = {**IDENTITY["header"], **MANAGED}
    assert h.post(PATH, CAP["body"], headers).status_code >= 500
    for _ in range(3):
        reply = h.post(PATH, CAP["body"], {**headers, "x-dot-bridge-environment": repeat})
        assert reply.status_code == 409 and reply.headers["x-should-retry"] == "false"
    assert len(h.asb.added) == 1 and h.log(4)[-1]["reason"] == "environment_effects"
    h.asb.add_user_message = send
    answer_with(h.asb, "next")
    message = dict(CAP["body"], input=[*CAP["body"]["input"], user("go on")])
    assert on_new_worker(h, message, headers) == "next"


@pytest.mark.parametrize("environment", ["managed", "none"])
def test_late_copy_of_a_lost_request_leaves_the_conversation_alone(env, monkeypatch, environment):
    """The next message waits at a tool call. The old request comes again."""
    h = env
    send = h.asb.add_user_message
    h.asb.add_user_message = Mock(side_effect=lambda *a, **kw: (_ for _ in ()).throw(lost("ADD_USER_MESSAGE")))
    old = turn_headers("first", environment)
    assert h.post(PATH, CAP["body"], old).status_code >= 500
    h.asb.add_user_message = send
    codex_turn_script(h.asb)
    advance(monkeypatch, h, replay.MAX_UNCERTAIN_S + 1)
    message = dict(CAP["body"], input=[*CAP["body"]["input"], user("go on")])
    if environment == "managed":
        # The service alone can distinguish refusal from a lost reply to an accepted submission.
        assert h.post(PATH, message, turn_headers("next", "none")).status_code in (409, 503)
        assert not h.asb.added and not h.asb.interrupts
        (prior,) = [
            replay.Receipt(path)
            for path in replay._pending_paths(h.home)
            if replay.Receipt(path).data.get("client_message_id")
        ]
        original = replay.saved_thread(h.home, prior.data)
        h.asb.listed_turns[original] = [
            dict(
                clientUserMessageId=prior.data["client_message_id"],
                admissionOutcome="ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_DENIED",
            )
        ]
    follow, thread = pause(h, turn_headers("next", "none"), message)
    replies = [h.post(PATH, CAP["body"], old) for _ in range(replay.MAX_CHECKS + 1)]
    expected_reason = "plane_changed" if environment == "managed" else "receipt_mismatch"
    assert replies[-1].status_code == 409 and h.log(6)[-1]["reason"] == expected_reason
    reply = h.post(PATH, follow, turn_headers("next", "none"))
    assert completed(reply)["output_text"] == "Done: CAPTURE-OK"
    assert [a["thread"] for a in h.asb.added] == [thread] and not h.asb.interrupts


# --- limits of a repeat ---


def test_rebuilds_without_a_receipt_are_limited(h, monkeypatch):
    headers = IDENTITY["header"]
    body, old = pause(h, headers)
    vanish(h.asb, old)
    send = h.asb.add_user_message
    h.asb.add_user_message = Mock(side_effect=lambda *a, **kw: (_ for _ in ()).throw(lost("ADD_USER_MESSAGE")))
    replies = [h.post(PATH, body, headers) for _ in range(6)]
    assert h.asb.add_user_message.call_count == provider_bridge.MAX_REBUILDS
    assert [r.status_code for r in replies[-3:]] == [409] * 3 and replies[-1].headers["x-should-retry"] == "false"
    assert h.log(7)[-1]["reason"] == "rebuild_limit"
    h.asb.add_user_message = send
    answer_with(h.asb, "continued")
    message = dict(body, input=[*body["input"], user("go on")])
    assert completed(h.post(PATH, message, headers))["output_text"] == "continued"


def test_repeat_limit_without_a_receipt_expires(h):
    headers = IDENTITY["header"]
    h.asb.add_user_message = Mock(side_effect=lambda *a, **kw: (_ for _ in ()).throw(lost("ADD_USER_MESSAGE")))
    for _ in range(provider_bridge.MAX_REBUILDS + 1):
        reply = h.post(PATH, CAP["body"], headers)
    assert reply.status_code == 409
    h.asb.add_user_message = type(h.asb).add_user_message.__get__(h.asb)
    answer_with(h.asb, "back")
    now = time.time() + replay.MAX_OUTAGE_S + 1
    h.server.bridge.clock = lambda: now
    assert completed(h.post(PATH, CAP["body"], headers))["output_text"] == "back"


@pytest.mark.parametrize(
    "info", ["contextWindowExceeded", {"string": "CODEX_ERROR_INFO_STRING_CONTEXT_WINDOW_EXCEEDED"}, "badRequest"]
)
def test_permanent_turn_failure_is_not_repeated(h, info):
    error = {"message": "refused", "codexErrorInfo": info}

    def fail(t, u, _):
        h.asb.listed_turns[t] = [dict(id=u, status="TURN_STATUS_FAILED", error=error)]
        return [notif("turnCompleted", threadId=t, turn=dict(id=u, status="TURN_STATUS_FAILED", error=error))]

    h.asb.script = fail
    for _ in range(4):
        assert sse_events(h.post(PATH, CAP["body"], CAP["headers"]).text)[-1]["type"] == "response.failed"
    assert len(h.asb.added) == 1


# --- access log ---


@pytest.mark.parametrize(
    ("details", "reason"),
    [
        ({"turn_failed": True, "service_code": "SERVER_OVERLOADED"}, "server_overloaded"),
        ({"turn_failed": True, "service_code": "free text of the service"}, "turn_failed"),
        ({"outage": True}, "service_unreachable"),
    ],
)
def test_reason_is_a_fixed_name(details, reason):
    assert refusal_reason(BridgeError("private words", code="asb_rpc_error", details=details)) == reason


def test_every_refusal_row_has_a_reason_and_a_version(h):
    body, _ = pause(h, IDENTITY["header"])
    secret = "private words"
    unknown = dict(body, input=[*body["input"][:-1], output("never-seen", secret)])
    assert h.post(PATH, unknown, IDENTITY["header"]).status_code == 409
    assert h.post(PATH, dict(body, tools=5), IDENTITY["header"]).status_code == 400
    assert h.post(PATH, dict(body, model="missing"), IDENTITY["header"]).status_code >= 400
    h.asb.script = lambda t, u, _: [done(t, u, "TURN_STATUS_FAILED")]
    assert sse_events(h.post(PATH, CAP["body"], {}).text)[-1]["type"] == "response.failed"
    rows = h.log(5)
    assert all(row["version"] == __version__ for row in rows)
    assert "reason" not in rows[0]
    unknown_tool, bad_tools, bad_model, failed_turn = (row["reason"] for row in rows[1:])
    assert unknown_tool == "unknown_tool_result" and bad_tools == "provider_bridge._array" and bad_model
    assert failed_turn in ("asb_rpc_error", "turn_failed")
    assert secret not in h.log_path.read_text(encoding="utf8")


class Client:
    """One tool conversation over one of the three protocols."""

    def __init__(self, h, wire):
        self.h, self.wire = h, wire
        self.path = {"responses": PATH, "chat": "/v1/chat/completions", "messages": "/v1/messages"}[wire]
        schema = {"type": "object"}
        function = {"name": "run", "parameters": schema}
        self.tool = {
            "responses": {"type": "function", **function},
            "chat": {"type": "function", "function": function},
            "messages": {"name": "run", "input_schema": schema},
        }[wire]
        self.history = [{"role": "user", "content": "start"}]

    def send(self, *results):
        added = [{"role": "user", "content": list(results)}] if results and self.wire == "messages" else list(results)
        body = {"model": "gpt-6.3-astra", "tools": [self.tool]}
        body["input" if self.wire == "responses" else "messages"] = [*self.history, *added]
        if self.wire == "messages":
            body["max_tokens"] = 100
        headers = {"session-id": "s", "anthropic-version": "2023-06-01", "x-claude-code-session-id": "s"}
        reply = self.h.post(self.path, body, headers)
        if reply.status_code == 200:
            self.history += added
        return reply

    def call(self, reply):
        """Take the reply into the history and return the ID of its tool call."""
        assert reply.status_code == 200, reply.text
        data = reply.json()
        if self.wire == "responses":
            self.history += data["output"]
            return data["output"][-1]["call_id"]
        if self.wire == "chat":
            message = data["choices"][0]["message"]
            self.history.append(message)
            return message["tool_calls"][-1]["id"]
        self.history.append({"role": "assistant", "content": data["content"]})
        return data["content"][-1]["id"]

    def result(self, cid, text, is_error=False):
        return {
            "responses": {"type": "function_call_output", "call_id": cid, "output": text},
            "chat": {"role": "tool", "tool_call_id": cid, "content": text},
            "messages": {"type": "tool_result", "tool_use_id": cid, "content": text},
        }[self.wire] | {"is_error": is_error}


def two_calls(h, wire):
    request = lambda t, u, rid: tool_req(t, u, rid, "run", {})  # noqa: E731
    h.asb.script = lambda t, u, _: [request(t, u, "cell")]
    h.asb.on_tool = lambda t, u, rid, *_: [request(t, u, "wait")] if rid == "cell" else [done(t, u)]
    client = Client(h, wire)
    return client, client.call(client.send())


@pytest.mark.parametrize("wire", ["responses", "chat", "messages"])
def test_later_error_is_context_for_an_answered_call(h, wire):
    """A background command answers at once. It fails minutes later, while another call waits."""
    client, cell = two_calls(h, wire)
    wait = client.call(client.send(client.result(cell, "started")))
    reply = client.send(client.result(wait, "waited"), client.result(cell, "command failed", True))
    assert reply.status_code == 200, reply.text
    assert [(rid, ok) for rid, ok, _ in h.asb.responses] == [("cell", True), ("wait", True)]
    text = flat(h.asb.responses[-1][2])
    assert text.startswith("waited") and "tool error" in text and "command failed" in text
    assert len(h.asb.added) == 1


@pytest.mark.parametrize("wire", ["responses", "chat", "messages"])
def test_success_and_error_for_an_open_call_are_refused(h, wire):
    """Nobody knows which of the two is the answer. Nothing goes out, and the call still waits."""
    client, cell = two_calls(h, wire)
    ok, error, other = (client.result(cell, *a) for a in (("same",), ("same", True), ("other", True)))
    pairs = [(ok, error), (error, ok), (ok, other), (other, ok)]
    for pair in pairs:
        reply = client.send(*pair)
        assert reply.status_code == 400 and "both a success and an error" in reply.text, reply.text
        assert not h.asb.responses
    end = time.monotonic() + 5
    while (log := h.log_path.read_text(encoding="utf8")).count("contradictory_tool_result") < len(pairs):
        assert time.monotonic() < end, log
        time.sleep(0.02)
    client.call(client.send(ok))
    assert [(rid, good, flat(text)) for rid, good, text in h.asb.responses] == [("cell", True, "same")]
    assert len(h.asb.added) == 1 and not h.asb.interrupts
