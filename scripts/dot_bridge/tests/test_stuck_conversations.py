# SPDX-License-Identifier: 0BSD
"""A lost worker turn blocks one conversation for a bounded time, and never for good."""

import copy
import json
import socket
import time
from unittest.mock import Mock

import pytest
from provider_harness import TOKEN, Harness, sse_events
from test_fix32_g1 import setup_pool
from test_provider_bridge import codex_turn_script, completed, fixture, follow_up
from test_worker_plane import done, notif, tool_req

from dot_bridge import __version__, http_server, provider_bridge, replay
from dot_bridge.asb import RPC_METHODS
from dot_bridge.errors import AsbRpcError, BridgeError, ThreadNotFoundError, refusal_reason

PATH = "/v1/responses"
CAP = fixture("codex_turn_request.json")
IDENTITY = {"keyed": CAP["headers"], "header": {"thread-id": "conversation"}, "anonymous": {}}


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
    """Move both the receipt clock and the binding clock."""
    now = time.time() + seconds
    clock = Mock(wraps=time)
    clock.time.side_effect = lambda: now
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
def test_new_message_after_a_disconnect_waits_for_a_bounded_time(h, status):
    """The client left during a turn, and nobody can show how that turn ended."""
    bridge = h.server.bridge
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
    if status:
        h.asb.listed_turns[old] = [dict(id="turn-1", status="TURN_STATUS_" + status)]
    answer_with(h.asb, "next")
    body = dict(CAP["body"], input=[*CAP["body"]["input"], user("next question")])
    headers = {**CAP["headers"], "x-codex-turn-id": "next", "turn-id": "next"}
    waiting = h.post(PATH, body, headers)
    assert waiting.status_code == 503
    assert h.log(1)[-1]["reason"] == "prior_request_open"
    now = time.time() + replay.MAX_UNCERTAIN_S + 1
    bridge.clock = lambda: now
    assert completed(h.post(PATH, body, headers))["output_text"] == "next"
    assert h.asb.added[-1]["thread"] != old and "turn-1" in h.asb.interrupts


def test_missing_binding_record(h, monkeypatch):
    headers = CAP["headers"]
    body, old = pause(h, headers)
    on_thread(h.asb, "respond_server_request", old, lost)
    assert h.post(PATH, body, headers).status_code == 503
    h.stop()
    for path in (h.home / ".dot_bridge" / "bindings").glob("*.json"):
        path.write_text("damaged")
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
def test_later_output_after_the_turn(h, identity):
    headers = IDENTITY[identity]
    body, thread = pause(h, headers)
    first = body["input"][-1]["call_id"]
    reply = completed(h.post(PATH, body, headers))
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
