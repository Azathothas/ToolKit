# SPDX-License-Identifier: 0BSD
"""An answer breaks off or gets lost on its way. A repeat of the same request never starts a second turn."""

import json
import time

import httpx
import pytest
from provider_harness import TOKEN, sse_events
from test_fix22_g4 import h as h
from test_fix22_g4 import rows
from test_fix24_turns import ANSWER, PATHS, Turn, consume, request
from test_fix41_recovery import client
from test_fix41_recovery import fast as fast
from test_provider_bridge import codex_turn_script, completed, fixture, follow_up
from test_r17_p2 import retried
from test_worker_plane import notif, tool_req

from dot_bridge import provider_bridge
from dot_bridge.asb import RPC_METHODS
from dot_bridge.errors import AsbRpcError
from dot_bridge.upstream import current_deadline

VERSION = {"anthropic-version": "2023-06-01"}


def streamed_text(reply, path):
    """The text of a whole stream. An answer read from the history has no usage, which `consume` needs."""
    frames = sse_events(reply.text)
    if path == "/v1/responses":
        assert frames[-1]["type"] == "response.completed"
        return "".join(f["delta"] for f in frames if f["type"] == "response.output_text.delta")
    if path == "/v1/messages":
        assert frames[-1]["type"] == "message_stop"
        return "".join(f["delta"].get("text", "") for f in frames if f["type"] == "content_block_delta")
    assert reply.text.rstrip().endswith("data: [DONE]")
    return "".join(f["choices"][0]["delta"].get("content") or "" for f in frames if f.get("choices"))


@pytest.mark.parametrize("restart", [False, True], ids=["live", "restart"])
@pytest.mark.parametrize("path", PATHS)
def test_repeat_after_a_lost_answer_gets_the_finished_answer(h, path, restart):
    """The client loses its connection after the first words. The turn itself ends well."""
    turn = Turn(h.asb, "ordinary")
    body = request(path, True)
    for stage in ("one", "two"):
        reply = h.post(path, body, {**VERSION, "idempotency-key": stage, "thread-id": "conversation"})
        consume(reply, path, body)
    finish, held = h.asb.on_tool, []

    def first_words(*args):
        held.extend(finish(*args))
        return [held.pop(0)]

    h.asb.on_tool = first_words
    headers = {**VERSION, "idempotency-key": "three", "thread-id": "conversation"}
    auth = {**headers, "Authorization": f"Bearer {TOKEN}"}
    with httpx.stream("POST", h.base + path, json=body, headers=auth, timeout=10) as broken:
        # Heartbeats keep the connection busy, so the time limit of the client alone would never end this wait.
        end = time.monotonic() + 10
        for line in broken.iter_lines():
            if "Found" in line:
                break
            assert time.monotonic() < end, "The first words never came."
        else:
            pytest.fail("The stream ended without the first words.")
    for event in held:
        h.asb.feed(turn.thread).put(event)
    row = rows(h, 3)[2]
    assert (row["status"], row["outcome"], row["error_code"]) == (499, "completed", "client_disconnected")
    if restart:
        h.restart()
    again = h.post(path, body, headers)
    assert again.headers["x-dot-bridge-replayed"] == "true"
    assert consume(again, path, body)[0] == ANSWER
    assert len(h.asb.added) == 1 and len(h.asb.responses) == 2 and not h.asb.interrupts


@pytest.mark.parametrize("path", PATHS)
def test_repeat_after_an_unreadable_answer_reads_it_again(h, fast, path):
    """The stream ends, the turn is over, and its history cannot be read. The repeat reads the same turn."""

    def script(thread, turn, _):
        h.asb.listed_turns[thread] = [{"id": turn, "status": "completed"}]
        return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="Found ", itemId="m"), None]

    def unreadable(*_, **__):
        raise AsbRpcError("x", method=RPC_METHODS["LIST_ITEMS"], rpc_code=5)

    h.asb.script, h.asb.list_items = script, unreadable
    body, headers = request(path, True), {**VERSION, "idempotency-key": "one", "thread-id": "conversation"}
    first = h.post(path, body, headers)
    assert "error" in first.text and ANSWER not in first.text
    assert rows(h)[0]["error_code"] == "stream_lost"
    final = {"string2": "MESSAGE_PHASE_STRING2_FINAL_ANSWER"}
    item = {"agentMessage": {"id": "m", "text": ANSWER, "phase": final}}
    h.asb.list_items = lambda *_, **__: {"data": {"values": [item]}}
    again = h.post(path, body, headers)
    assert again.status_code == 200 and "error" not in again.text.replace('"error": null', ""), again.text
    assert streamed_text(again, path) == ANSWER
    assert len(h.asb.added) == 1 and not h.asb.interrupts


def test_unconfirmed_tool_result_ends_early_and_goes_to_the_open_call(h, tmp_path):
    """Field rows: 503 after 61 s without output, and each repeat then started a new thread."""
    cap = fixture("codex_turn_request.json")
    codex_turn_script(h.asb)
    call = completed(h.post(PATHS[0], cap["body"], cap["headers"]))["output"][-1]
    body = follow_up(cap["body"], call, "tool result")
    [turn] = h.asb.added
    h.asb.listed_turns[turn["thread"]] = [dict(id=turn["turn"], status="TURN_STATUS_IN_PROGRESS")]
    waits = []

    def silent(sent):
        waits.append(sent.extensions["timeout"]["read"])
        raise httpx.ReadTimeout("no reply", request=sent)

    (tmp_path / "service").mkdir()
    service = client(tmp_path / "service", silent)
    send, h.asb.respond_server_request = h.asb.respond_server_request, service.respond_server_request
    lost = h.post(PATHS[0], body, cap["headers"])
    assert lost.status_code == 503 and int(lost.headers["Retry-After"]) > 0, lost.text
    # Sent once, and given up while the repeat can still find the open call.
    assert len(waits) == 1 and waits[0] < provider_bridge.UNCERTAIN_S - 4
    h.asb.respond_server_request = send
    attach = h.asb.attach

    def still_open(thread, **kwargs):
        if not h.asb.responses:
            yield tool_req(thread, turn["turn"], "r1", "exec", {"input": "x"}, ns="local__functions")
        yield from attach(thread, **kwargs)

    h.asb.attach = still_open
    assert completed(retried(h, body, cap["headers"]))["output_text"] == "Done: CAPTURE-OK"
    assert h.asb.responses == [("r1", True, "tool result")]
    assert h.asb.added == [turn] and not h.asb.interrupts


@pytest.mark.parametrize(("size", "least", "most"), [(10, 14, 15.1), (2_000_000, 34, 35.1)])
def test_a_large_tool_result_has_more_time(h, size, least, most):
    cap = fixture("codex_turn_request.json")
    codex_turn_script(h.asb)
    call = completed(h.post(PATHS[0], cap["body"], cap["headers"]))["output"][-1]
    send, left = h.asb.respond_server_request, []

    def measured(*args, **kwargs):
        left.append((current_deadline() or float("inf")) - time.monotonic())
        return send(*args, **kwargs)

    h.asb.respond_server_request = measured
    body = follow_up(cap["body"], call, "x" * size)
    assert len(json.dumps(body)) > size
    completed(h.post(PATHS[0], body, cap["headers"]))
    assert len(left) == 1 and least < left[0] < most
