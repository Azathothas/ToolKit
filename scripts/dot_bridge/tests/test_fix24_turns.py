# SPDX-License-Identifier: 0BSD
"""One ASB turn, three model calls, two tools. All transport tests are offline."""

import json
import threading
from unittest.mock import Mock

import httpx
import pytest
from provider_harness import CATALOG, TOKEN, Harness, sse_events
from test_fix20_g2b import call
from test_fix_f import wait_ready
from test_round3_core import dispatcher as dispatcher
from test_w3_e import fold
from test_worker_plane import FakeAsb, done, notif, tool_req

from dot_bridge import asb, hedge, worker_plane
from dot_bridge.analytics import AnalyticsLedger

MODEL = CATALOG[0]["slug"]
CASES = ["ordinary", "snapshot", "reattach", "turns", "items", "empty", "repeat", "whitespace", "anonymous"]
PATHS = ["/v1/responses", "/v1/messages", "/v1/chat/completions"]
TOOL = {"name": "inspect", "parameters": {"type": "object", "properties": {"part": {"type": "integer"}}}}
ANSWER = "Found two files."


class Turn:
    def __init__(self, rpc, case, *, native=False):
        self.rpc = rpc
        self.case = case
        self.native = native
        self.text = ["I'll list the files.", "I'll check the count.", ANSWER]
        if case == "repeat":
            self.text[1] = ANSWER
        self.items = [self.message(i, text) for i, text in enumerate(self.text)]
        rpc.script = self.begin
        rpc.on_tool = self.reply
        self.replayed = []
        original = rpc.attach

        def attach(t, **kwargs):
            if self.replayed and self.case == "reattach":
                rpc.attach_count += 1
                kwargs["on_connected"]()
                yield from self.replayed
                return
            yield from original(t, **kwargs)

        rpc.attach = attach

    def key(self, i):
        return {} if self.case == "anonymous" else {"itemId": f"m{i}"}

    def message(self, i, text):
        phase = (
            {"string": "MESSAGE_PHASE_STRING_COMMENTARY"}
            if i < 2
            else {"string2": "MESSAGE_PHASE_STRING2_FINAL_ANSWER"}
        )
        return {"agentMessage": dict(text=text, phase=phase, **self.key(i))}

    def delta(self, i, text):
        return notif("itemAgentMessageDelta", threadId=self.thread, turnId=self.turn, delta=text, **self.key(i))

    def complete(self, item):
        return notif("itemCompleted", threadId=self.thread, turnId=self.turn, item=item)

    def usage(self, i):
        return notif(
            "threadTokenUsageUpdated",
            threadId=self.thread,
            turnId=self.turn,
            eventId=f"usage{i}",
            tokenUsage={
                "last": {"inputTokens": 10 + i, "outputTokens": 2, "reasoningOutputTokens": 1, "cachedInputTokens": 0}
            },
        )

    def stage(self, i):
        events = [self.delta(i, self.text[i]), self.complete(self.items[i]), self.usage(i)]
        if self.native:
            action = {
                "commandExecution": {"id": f"task{i}", "command": "inspect", "status": "completed", "exitCode": 0}
            }
            events.extend(
                [notif("itemStarted", threadId=self.thread, turnId=self.turn, item=action), self.complete(action)]
            )
        else:
            events.append(tool_req(self.thread, self.turn, f"r{i}", "inspect", {"part": i}))
        return events

    def begin(self, t, u, _):
        self.thread, self.turn = t, u
        events = self.stage(0)
        if self.native:
            events += self.stage(1) + self.finish()
        return events

    def reply(self, t, u, rid, out, success):
        assert (t, u) == (self.thread, self.turn) and success and out
        if rid == "r0":
            return self.stage(1)
        assert rid == "r1"
        return self.finish()

    def finish(self):
        t, u = self.thread, self.turn
        history = [{"item": m} for m in self.items]
        terminal = done(t, u)
        pieces = ["Found", " ", "two", " files."]
        lead = []
        if self.case in ("empty", "whitespace"):
            blank = "" if self.case == "empty" else "  "
            lead = [self.delta(3, blank), self.complete(self.message(3, blank))]
        deltas = [self.delta(2, x) for x in pieces]
        complete = [self.complete(self.items[2]), self.usage(2), terminal]
        if self.case == "snapshot":
            terminal["result"]["notification"]["turnCompleted"]["params"]["turn"]["items"] = {"values": history}
            return [self.usage(2), terminal]
        if self.case in ("items", "turns"):
            turn = dict(id=u, status="completed")
            if self.case == "turns":
                turn["items"] = history
            else:
                self.rpc.list_items = Mock(return_value={"data": {"values": history}})
            self.rpc.listed_turns[t] = [turn]
            return [*deltas[:2], self.usage(2), None]
        if self.case == "reattach":
            self.rpc.listed_turns[t] = [dict(id=u, status="in_progress")]
            terminal["result"]["notification"]["turnCompleted"]["params"]["turn"]["items"] = {"values": history}
            self.replayed = self.stage(0) + self.stage(1) + deltas + complete
            return [*deltas[:2], None]
        return lead + deltas + complete


@pytest.fixture(params=CASES)
def variant(request, monkeypatch):
    monkeypatch.setattr(asb, "backoff", lambda *a, **kw: 0)
    return request.param


def test_callback(variant):
    rpc = FakeAsb()
    scenario = Turn(rpc, variant)
    chunks = []
    result = asb.AsbClient.run_turn(
        rpc,
        "check",
        thread_id="thread",
        ephemeral=False,
        tool_handler=lambda *_: "ok",
        on_delta=chunks.append,
        timeout=5,
    )
    assert result.status == "completed" and result.text == ANSWER
    assert "".join(chunks) == "".join(scenario.text[:2]) + ("  " if variant == "whitespace" else "") + ANSWER
    assert result.usage["total_tokens"] == 39 and result.usage["model_calls"] == 3
    assert len(rpc.added) == 1 and len(rpc.responses) == 2


def test_paused_driver(tmp_path, variant):
    rpc = FakeAsb()
    scenario = Turn(rpc, variant)
    driver = asb.AsbTurnDriver(rpc, "thread", drift_home=tmp_path)
    driver.start("check", model=MODEL, effort=None)
    for i in range(2):
        events = list(driver.events(timeout=3))
        assert "".join(e.text for e in events if e.type == "text_delta") == scenario.text[i]
        assert driver.status == "awaiting_tools"
        driver.submit_tool_output(f"r{i}", "ok")
    events = list(driver.events(timeout=4))
    assert [e.type for e in events if e.terminal] == ["completed"]
    assert "".join(e.text for e in events if e.type == "text_delta").strip() == ANSWER
    assert driver.text == ANSWER and driver.text_complete
    assert driver.meter.report()["total_tokens"] == 39
    assert len(rpc.added) == 1 and len(rpc.responses) == 2


def test_mcp_worker(dispatcher, variant):
    d, b = dispatcher
    Turn(b.asb, variant, native=True)
    call(d, "spawn", name="team", prompt="check")
    [item] = wait_ready(d, ["team"])
    assert item["status"] == "completed"
    result = call(d, "result", name="team", turn=1)
    assert result["text"] == ANSWER
    assert result["usage"]["total_tokens"] == 39
    assert len(b.asb.added) == 1


def request(path, stream):
    body = dict(model=MODEL, stream=stream)
    if path == PATHS[0]:
        return dict(
            body, input=[dict(type="message", role="user", content="check")], tools=[dict(type="function", **TOOL)]
        )
    body["messages"] = [dict(role="user", content="check")]
    if path == PATHS[1]:
        return dict(body, max_tokens=128, tools=[dict(name="inspect", input_schema=TOOL["parameters"])])
    return dict(
        body,
        tools=[dict(type="function", function=TOOL)],
        **({"stream_options": {"include_usage": True}} if stream else {}),
    )


def consume(response, path, body):
    assert response.status_code == 200
    frames = sse_events(response.text) if body["stream"] else []
    assert not any("error" in f or f.get("type") in ("error", "response.failed") for f in frames)
    if path == PATHS[0]:
        result = frames[-1]["response"] if frames else response.json()
        assert result["status"] == "completed"
        if frames:
            assert (
                "".join(f["delta"] for f in frames if f["type"] == "response.output_text.delta")
                == result["output_text"]
            )
        body["input"].extend(result["output"])
        for item in result["output"]:
            if item["type"] == "function_call":
                body["input"].append(dict(type="function_call_output", call_id=item["call_id"], output="ok"))
        return result["output_text"], result["usage"]["total_tokens"]
    if path == PATHS[1]:
        result = fold(frames) if frames else response.json()
        blocks = result["content"]
        body["messages"].append(dict(role="assistant", content=blocks))
        tools = [dict(type="tool_result", tool_use_id=b["id"], content="ok") for b in blocks if b["type"] == "tool_use"]
        if tools:
            body["messages"].append(dict(role="user", content=tools))
        usage = result["usage"]
        return "".join(b["text"] for b in blocks if b["type"] == "text"), usage["input_tokens"] + usage["output_tokens"]
    if frames:
        assert response.text.rstrip().endswith("data: [DONE]")
        deltas = [f["choices"][0]["delta"] for f in frames if f.get("choices")]
        message = dict(
            role="assistant",
            content="".join(d.get("content", "") for d in deltas),
            tool_calls=[c for d in deltas for c in d.get("tool_calls", [])],
        )
        usage = frames[-1]["usage"]
    else:
        result = response.json()
        message = result["choices"][0]["message"]
        usage = result["usage"]
    body["messages"].append(message)
    for c in message.get("tool_calls", []):
        body["messages"].append(dict(role="tool", tool_call_id=c["id"], content="ok"))
    return message["content"], usage["total_tokens"]


@pytest.fixture
def gateway(tmp_path):
    h = Harness(tmp_path, confirm_wait_seconds=0, sse_keepalive_seconds=10)
    h.bundle.ledger = AnalyticsLedger(h.home)
    try:
        yield h
    finally:
        h.stop()


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("path", PATHS)
def test_wires_and_replay(gateway, variant, path, stream):
    h = gateway
    scenario = Turn(h.asb, variant)
    body = request(path, stream)
    for i, expected in enumerate(scenario.text):
        headers = {"anthropic-version": "2023-06-01", "idempotency-key": f"stage-{i}", "thread-id": "conversation"}
        reply = h.post(path, body, headers)
        assert reply.status_code == 200
        sent = json.loads(json.dumps(body))
        text, usage = consume(reply, path, body)
        again = h.post(path, sent, headers)
        assert again.headers.get("x-dot-bridge-replayed") == "true"
        if path == PATHS[2] and stream:
            assert [f for f in sse_events(reply.text) if f.get("choices") or "usage" in f] == sse_events(again.text)
        else:
            assert again.content == reply.content
        expected = ("  " if i == 2 and variant == "whitespace" else "") + expected
        assert text == expected and usage == 12 + i
    assert len(h.asb.added) == 1 and len(h.asb.responses) == 2 and not h.asb.interrupts
    assert h.bundle.ledger.summarize()["totals"]["total_tokens"] == 39


@pytest.mark.parametrize("path", PATHS)
def test_live_join(gateway, variant, path, monkeypatch):
    h = gateway
    # The producer holds the answer until both clients see the stream headers.
    monkeypatch.setattr(h.server.state, "keepalive_seconds", lambda: 1.0)
    scenario = Turn(h.asb, variant)
    body = request(path, True)
    for i in range(2):
        headers = {"anthropic-version": "2023-06-01", "idempotency-key": f"stage-{i}", "thread-id": "join"}
        assert consume(h.post(path, body, headers), path, body)[0] == scenario.text[i]
    original = h.asb.on_tool
    ready = threading.Event()

    def hold(*args):
        scenario.release = original(*args)
        ready.set()
        return []

    h.asb.on_tool = hold
    headers.update({"idempotency-key": "final", "Authorization": "Bearer " + TOKEN})
    with (
        httpx.Client(base_url=h.base, trust_env=False, headers=headers, timeout=6) as client,
        client.stream("POST", path, json=body) as first,
        client.stream("POST", path, json=body) as second,
    ):
        assert ready.wait(2) and second.headers["x-dot-bridge-replayed"] == "true"
        for frame in scenario.release:
            h.asb.feed(scenario.thread).put(frame)
        first.read()
        second.read()
        assert sse_events(first.text) == sse_events(second.text)
        assert consume(second, path, body)[0] == ("  " if variant == "whitespace" else "") + ANSWER
    assert len(h.asb.added) == 1 and len(h.asb.responses) == 2


def test_hedge(gateway, variant, monkeypatch):
    h = gateway
    h.config["hedge_first_output"] = 0.02
    h.restart()
    scenario = Turn(h.asb, variant, native=True)
    h.asb.script = lambda *args: [] if len(h.asb.added) == 1 else scenario.begin(*args)
    monkeypatch.setattr(hedge, "degraded", lambda *_: True)

    def spare(pool, key, *, primary, **kw):
        from test_worker_plane import overloaded

        first = h.asb.added[0]
        h.asb.feed(first["thread"]).put(overloaded(first["thread"], first["turn"]))
        return pool.acquire(
            key,
            model=MODEL,
            effort=primary.requested.get("effort"),
            tools=[],
            fresh=True,
            context_window=primary.requested.get("context_window"),
            developer_instructions=None,
        )

    monkeypatch.setattr(worker_plane.WorkerPool, "acquire_spare", spare)
    reply = h.post(PATHS[0], dict(model=MODEL, stream=True, input="check"))
    result = sse_events(reply.text)[-1]
    assert result["type"] == "response.completed"
    assert (
        result["response"]["output_text"]
        == "".join(scenario.text[:2]) + ("  " if variant == "whitespace" else "") + ANSWER
    )
    assert result["response"]["usage"]["total_tokens"] == 39
    assert len(h.asb.added) == 2 and scenario.turn not in h.asb.interrupts


@pytest.mark.parametrize("bad", ["", "Found", "two files.", "Edited.", "Found two files!"])
@pytest.mark.parametrize("source", ["item", "terminal", "items"])
def test_changed_message(tmp_path, bad, source):
    rpc = FakeAsb()
    turn = Turn(rpc, "ordinary", native=True)

    def script(t, u, text):
        events = turn.begin(t, u, text)
        wrong = turn.message(2, bad)
        if source == "item":
            return [*events[:-3], turn.complete(wrong), done(t, u)]
        if source == "terminal":
            end = done(t, u)
            end["result"]["notification"]["turnCompleted"]["params"]["turn"]["items"] = [wrong]
            return [*events[:-1], end]
        rpc.listed_turns[t] = [dict(id=u, status="completed")]
        rpc.list_items = Mock(return_value={"items": [wrong]})
        return [*events[:-1], None]

    rpc.script = script
    driver = asb.AsbTurnDriver(rpc, "thread", drift_home=tmp_path)
    driver.start("check", model=MODEL, effort=None)
    assert driver.wait(4) == "failed" and driver.error_code == "stream_lost"


def test_changed_commentary(tmp_path):
    rpc = FakeAsb()
    turn = Turn(rpc, "ordinary", native=True)

    def script(t, u, text):
        events = turn.begin(t, u, text)
        events[1] = turn.complete(turn.message(0, "different"))
        return events

    rpc.script = script
    driver = asb.AsbTurnDriver(rpc, "thread", drift_home=tmp_path)
    driver.start("check", model=MODEL, effort=None)
    assert driver.wait(4) == "failed" and driver.error_code == "stream_lost"


@pytest.mark.parametrize("scenario", ["omitted_id", "added_id", "anonymous_reconnect", "duplicate", "equal_messages"])
def test_message_identity_changes(tmp_path, scenario):
    rpc = FakeAsb()
    turn = Turn(rpc, "ordinary", native=True)

    def script(t, u, text):
        events = turn.begin(t, u, text)
        if scenario == "anonymous_reconnect":
            turn.case = "anonymous"
            turn.items = [turn.message(i, v) for i, v in enumerate(turn.text)]
            events = turn.stage(0) + turn.stage(1) + turn.finish()
            turn.case = "reattach"
            turn.replayed = events
            rpc.list_items = Mock(return_value={"items": turn.items})
            return [*events[:-5], None]
        if scenario == "duplicate":
            return [
                *events[:10],
                turn.complete({"agentMessage": {"text": ANSWER}}),
                turn.complete({"agentMessage": {"text": ANSWER}}),
                done(t, u),
            ]
        if scenario == "equal_messages":
            return [*events[:-1], turn.delta(5, ANSWER), turn.complete(turn.message(5, ANSWER)), done(t, u)]
        if scenario == "added_id":
            turn.case = "anonymous"
            turn.items = [turn.message(i, v) for i, v in enumerate(turn.text)]
            events = turn.stage(0) + turn.stage(1) + turn.finish()
        item = dict(text=ANSWER)
        if scenario == "added_id":
            item["itemId"] = "new"
        rpc.listed_turns[t] = [dict(id=u, status="completed", items=[{"agentMessage": item}])]
        return [*events[:-1], None]

    rpc.script = script
    driver = asb.AsbTurnDriver(rpc, "thread", drift_home=tmp_path)
    driver.start("check", model=MODEL, effort=None)
    events = list(driver.events(timeout=4))
    expected = ANSWER * 2 if scenario == "equal_messages" else ANSWER
    assert driver.status == "completed" and driver.text == expected
    assert "".join(e.text for e in events if e.type == "text_delta") == "".join(turn.text[:2]) + expected


@pytest.mark.parametrize("bad", ["", "Found", "two files.", "Changed."])
@pytest.mark.parametrize("callback", [False, True])
def test_history_without_identity_cannot_replace_last(tmp_path, bad, callback):
    rpc = FakeAsb()
    turn = Turn(rpc, "ordinary", native=True)

    def script(t, u, text):
        events = turn.begin(t, u, text)
        events[-1]["result"]["notification"]["turnCompleted"]["params"]["turn"]["items"] = [
            {"agentMessage": {"text": bad}}
        ]
        return events

    rpc.script = script
    if callback:
        from dot_bridge.errors import BridgeError

        with pytest.raises(BridgeError) as error:
            asb.AsbClient.run_turn(rpc, "check", thread_id="thread", on_delta=lambda _: None, timeout=4)
        assert error.value.code == "stream_lost"
    else:
        driver = asb.AsbTurnDriver(rpc, "thread", drift_home=tmp_path)
        driver.start("check", model=MODEL, effort=None)
        assert driver.wait(4) == "failed" and driver.error_code == "stream_lost"


def test_contradiction_before_tool(tmp_path):
    rpc = FakeAsb()
    turn = Turn(rpc, "ordinary")

    def script(t, u, text):
        events = turn.begin(t, u, text)
        events[1] = turn.complete(turn.message(0, "changed"))
        return events

    rpc.script = script
    driver = asb.AsbTurnDriver(rpc, "thread", drift_home=tmp_path)
    driver.start("check", model=MODEL, effort=None)
    events = list(driver.events(timeout=3))
    assert driver.error_code == "stream_lost" and not any(e.type == "tool_call" for e in events)


@pytest.mark.parametrize("callback", [False, True])
def test_replayed_last_message_must_not_shrink(tmp_path, callback, monkeypatch):
    from dot_bridge.errors import BridgeError

    monkeypatch.setattr(asb, "backoff", lambda *args, **kwargs: 0)
    rpc = FakeAsb()
    turn = Turn(rpc, "reattach", native=True)

    def script(t, u, text):
        events = turn.begin(t, u, text)
        turn.replayed = turn.stage(0) + turn.stage(1) + [turn.delta(2, "Fou"), done(t, u)]
        return events

    rpc.script = script
    if callback:
        with pytest.raises(BridgeError) as bad:
            asb.AsbClient.run_turn(
                rpc, "check", thread_id="thread", ephemeral=False, on_delta=lambda _: None, timeout=4
            )
        assert bad.value.code == "stream_lost"
    else:
        driver = asb.AsbTurnDriver(rpc, "thread", drift_home=tmp_path)
        driver.start("check", model=MODEL, effort=None)
        assert driver.wait(4) == "failed" and driver.error_code == "stream_lost"


def test_unkeyed_item_keeps_legacy_last_answer(tmp_path):
    rpc = FakeAsb()
    turn = Turn(rpc, "ordinary", native=True)

    def script(t, u, text):
        events = turn.begin(t, u, text)
        for event in events:
            data = event["result"]["notification"].get("itemCompleted", {}).get("params", {}).get("item", {})
            if message := data.get("agentMessage"):
                message.pop("itemId")
                message.pop("phase")
        return events

    rpc.script = script
    driver = asb.AsbTurnDriver(rpc, "thread", drift_home=tmp_path)
    driver.start("check", model=MODEL, effort=None)
    assert driver.wait(4) == "completed"
    assert driver.text == ANSWER
    assert driver._emitted_text == "".join(turn.text)


@pytest.mark.parametrize("callback", [True, False])
def test_delta_only_tool_loop_preserves_all_fragments(tmp_path, callback):
    rpc = FakeAsb()
    turn = Turn(rpc, "ordinary")

    def deltas_only(events):
        return [event for event in events if "itemCompleted" not in event["result"].get("notification", {})]

    rpc.script = lambda *args: deltas_only(turn.begin(*args))
    rpc.on_tool = lambda *args: deltas_only(turn.reply(*args))
    expected = "".join(turn.text)
    if callback:
        chunks = []
        result = asb.AsbClient.run_turn(
            rpc, "check", thread_id="thread", tool_handler=lambda *_: "ok", on_delta=chunks.append, timeout=4
        )
        assert result.text == "".join(chunks) == expected
    else:
        driver = asb.AsbTurnDriver(rpc, "thread", drift_home=tmp_path)
        driver.start("check", model=MODEL, effort=None)
        for i in range(2):
            assert list(driver.events(timeout=3))[-1].type == "tool_call"
            driver.submit_tool_output(f"r{i}", "ok")
        assert driver.wait(4) == "completed" and driver.text == expected


@pytest.mark.parametrize("prior_completed", [False, True])
def test_equal_snapshot_after_tool_is_new_output(tmp_path, prior_completed):
    rpc = FakeAsb()
    scenario = Turn(rpc, "anonymous")

    def script(t, u, text):
        scenario.thread, scenario.turn = t, u
        before = [scenario.delta(0, ANSWER)]
        if prior_completed:
            before.append(scenario.complete({"agentMessage": {"text": ANSWER}}))
        return [*before, tool_req(t, u, "r0", "inspect", {})]

    rpc.script = script
    rpc.on_tool = lambda t, u, *a: [scenario.complete({"agentMessage": {"text": ANSWER}}), done(t, u)]
    driver = asb.AsbTurnDriver(rpc, "thread", drift_home=tmp_path)
    driver.start("check", model=MODEL, effort=None)
    assert list(driver.events(timeout=3))[-1].type == "tool_call"
    driver.submit_tool_output("r0", "ok")
    after = list(driver.events(timeout=3))
    assert driver.status == "completed" and driver.text == ANSWER
    assert [e.text for e in after if e.type == "text_delta"] == [ANSWER]


def test_changed_anonymous_history_commentary(tmp_path):
    rpc = FakeAsb()
    scenario = Turn(rpc, "anonymous", native=True)

    def script(t, u, text):
        events = scenario.begin(t, u, text)
        rpc.listed_turns[t] = [
            dict(id=u, status="completed", items=[scenario.message(0, "edited"), *scenario.items[1:]])
        ]
        return [*events[:-1], None]

    rpc.script = script
    driver = asb.AsbTurnDriver(rpc, "thread", drift_home=tmp_path)
    driver.start("check", model=MODEL, effort=None)
    assert driver.wait(4) == "failed" and driver.error_code == "stream_lost"


def test_interrupted_history_retains_partial_callback():
    rpc = FakeAsb()
    scenario = Turn(rpc, "ordinary", native=True)

    def script(t, u, text):
        events = scenario.begin(t, u, text)
        rpc.listed_turns[t] = [dict(id=u, status="interrupted", items=[scenario.message(2, "Found two")])]
        return [*events[:-6], None]

    rpc.script = script
    chunks = []
    result = asb.AsbClient.run_turn(
        rpc, "check", thread_id="thread", ephemeral=False, on_delta=chunks.append, timeout=4
    )
    assert result.status == "cancelled" and result.text == "Found two"
    assert "".join(chunks) == "".join(scenario.text[:2]) + "Found two"
