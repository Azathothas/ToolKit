# SPDX-License-Identifier: 0BSD
"""Replayed Responses tool results must not consume the next pause."""

import json

import pytest
from provider_harness import fixture
from test_provider_bridge import completed, follow_up
from test_provider_bridge import harness as harness
from test_worker_plane import done, notif, tool_req

from dot_bridge.provider_bridge import item_hash


@pytest.mark.parametrize("history", ["legacy", "short_prefix", "duplicate"])
def test_answer_81_after_refused_history(harness, history):
    asb = harness.asb
    cap = fixture("codex_turn_request.json")
    initial = cap["body"]

    def call(thread, turn, rid):
        return tool_req(thread, turn, rid, "exec", {"input": rid}, ns="local__functions")

    def post(body):
        return harness.post("/v1/responses", body, cap["headers"])

    asb.script = lambda thread, turn, text: [call(thread, turn, "r80")]

    def on_tool(thread, turn, rid, out, ok):
        if rid == "r81":
            return [done(thread, turn)]
        signals = [
            notif("threadTokenUsageUpdated", threadId=thread, turnId=turn, tokenUsage={"last": {"inputTokens": n}})
            for n in (163000, 163850)
        ]
        return [
            *signals,
            notif("itemReasoningSummaryTextDelta", threadId=thread, turnId=turn, delta="Thinking"),
            notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="Waiting.", itemId="m1"),
            call(thread, turn, "r81"),
        ]

    asb.on_tool = on_tool
    call80 = completed(post(initial))["output"][-1]
    previous = follow_up(initial, call80, "result 80")
    pause = completed(post(previous))
    assert pause["usage"]["input_tokens"] == 326850
    assert [item["type"] for item in pause["output"]] == ["reasoning", "message", "custom_tool_call"]
    call81 = pause["output"][-1]
    harness.stop()
    (path,) = (harness.home / ".dot_bridge" / "bindings").glob("*.json")
    record = json.loads(path.read_text())
    assert record["paused"]["calls"] == {call81["call_id"]: "r81"}
    assert record["answered"] == ["r80"]
    assert record["prefix"][-2:] == [item_hash(item) for item in previous["input"][-2:]]
    if history == "short_prefix":
        # Simulate losing the last two input hashes independently of the saved pause.
        del record["prefix"][-2:]
    elif history == "legacy":
        record.pop("answer_proofs", None)
        record.pop("incomplete_call_history", None)
    path.write_text(json.dumps(record))
    attach = asb.attach

    def replay(tid, **kwargs):
        yield call(tid, asb.added[0]["turn"], "r81")
        yield from attach(tid, **kwargs)

    asb.attach = replay
    harness.start()
    replayed = follow_up(previous, call81, "result 81")
    replayed["input"][-2:-2] = pause["output"][:-1]
    if history == "legacy":
        replayed["input"].insert(-2, previous["input"][-1])

    # Neither refusal may deliver a partial batch or advance the saved pause.
    if history != "short_prefix":
        stale = {**previous, "input": [*previous["input"], previous["input"][-1]]}
        assert post(stale).status_code == 409
        changed = {**previous["input"][-1], "output": "different historical output"}
        bad = {**replayed, "input": [*previous["input"], changed, *pause["output"], replayed["input"][-1]]}
        assert post(bad).json()["error"]["code"] == "conversation_conflict"
    for extra, code in [
        ({"call_id": "call_never_emitted"}, "conversation_conflict"),
        ({"output": "changed result"}, "validation_error"),
    ]:
        bad = {**replayed, "input": [*replayed["input"], {**replayed["input"][-1], **extra}]}
        response = post(bad)
        assert response.json()["error"]["code"] == code
        assert asb.responses == [("r80", True, "result 80")]

    if history == "duplicate":
        replayed["input"].append({**replayed["input"][-1], "is_error": False, "id": "another_item_id"})
    response = post(replayed)
    assert response.status_code == 200, response.text
    assert completed(response)["status"] == "completed"
    assert asb.responses == [("r80", True, "result 80"), ("r81", True, "result 81")]
    assert len(asb.added) == len(asb.forks) == 1


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("current_first", [False, True])
def test_headerless_mixed_answers(harness, restart, current_first):
    body = fixture("codex_turn_request.json")["body"]
    asb = harness.asb

    def call(thread, turn, rid):
        return tool_req(thread, turn, rid, "exec", {"input": rid}, ns="local__functions")

    def post(body):
        return completed(harness.post("/v1/responses", body, {}))

    asb.script = lambda thread, turn, text: [call(thread, turn, "old")]
    asb.on_tool = lambda th, tr, rid, out, ok: [call(th, tr, "current") if rid == "old" else done(th, tr)]
    old = post(body)["output"][-1]
    previous = follow_up(body, old, "first")
    current = post(previous)["output"][-1]
    if restart:
        harness.stop()
        attach = asb.attach

        def recover(tid, **kwargs):
            yield call(tid, asb.added[0]["turn"], "current")
            yield from attach(tid, **kwargs)

        asb.attach = recover
        harness.start()
    retry = follow_up(previous, current, "second")
    retry["input"].insert(len(retry["input"]) if current_first else -1, previous["input"][-1])
    assert post(retry)["status"] == "completed"
    assert asb.responses == [("old", True, "first"), ("current", True, "second")]
    assert len(asb.forks) == 1


def test_independent_import_completes_prefix_declaration(harness):
    body = fixture("codex_turn_request.json")["body"]
    call = dict(type="custom_tool_call", call_id="client-side-1", name="exec", input="fixture")
    initial = {**body, "input": [*body["input"], call]}
    rpc = harness.asb
    rpc.script = lambda th, tr, _: [tool_req(th, tr, "separate", "exec", {"input": "fixture"}, ns="local__functions")]
    pause = completed(harness.post("/v1/responses", initial, {"thread-id": "separate"}))
    assert pause["output"][-1]["type"] == "custom_tool_call"
    rpc.script = lambda th, tr, _: [done(th, tr)]
    answer = dict(type="custom_tool_call_output", call_id=call["call_id"], output="fixture result")
    transcript = [*initial["input"], answer, dict(type="message", role="user", content="Summarize")]
    response = harness.post("/v1/responses", {**body, "input": transcript}, {})
    assert response.status_code == 200, response.text
    assert len(rpc.forks) == 2 and rpc.responses == []
    # Importing the independent transcript leaves the original pause available to its owner.
    rpc.on_tool = lambda th, tr, rid, out, ok: [done(th, tr)]
    resume = follow_up(initial, pause["output"][-1], "owner result")
    response = harness.post("/v1/responses", resume, {"thread-id": "separate"})
    assert completed(response)["status"] == "completed"
    assert rpc.responses == [("separate", True, "owner result")]
    assert len(rpc.forks) == 2
