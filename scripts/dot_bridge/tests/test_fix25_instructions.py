# SPDX-License-Identifier: 0BSD
"""An OK UpdateConfig is deliberately insufficient to pass these tests."""

import pytest
from provider_harness import Harness
from test_round3_core import dispatcher as dispatcher
from test_worker_plane import FakeAsb, FakeBackend, done, drain, make_pool, notif

from dot_bridge import agent_spec
from dot_bridge.errors import BridgeError
from dot_bridge.result_files import extract_files

MODEL = "gpt-6.3-astra"
OPTIONS = dict(model=MODEL, effort="low")


def scripted(asb):
    # Independent of UpdateConfig. Only AddUserMessage changes the active rules.
    held = {}

    def answer(thread, turn, text):
        msg = next(m for m in asb.added if m["turn"] == turn)
        if msg.get("developer_instructions") is not None:
            held[thread] = msg["developer_instructions"]
        answer = next((w for w in ("ZEBRA", "OTTER") if w in held.get(thread, "")), "ignored")
        return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=answer), done(thread, turn)]

    asb.script = answer
    return held


def acquire(pool, rule, **kw):
    return pool.acquire("k", **OPTIONS, context_window=None, tools=[], developer_instructions=rule, **kw)


def ask(session):
    h = session.start_turn("test", **OPTIONS)
    drain(h)
    return h.text


def test_delivery_and_loss(tmp_path):
    asb = FakeAsb()
    held = scripted(asb)
    pool = make_pool(tmp_path, FakeBackend(), asb)
    rule = "ZEBRA" + "x" * 60000
    try:
        s = acquire(pool, rule)
        assert ask(s) == "ZEBRA"
        sent = asb.added[-1]["developer_instructions"]
        assert sent == asb.updates[-1]["developer_instructions"] and sent.count(rule) == 1
        assert s.confirmed["instruction_tokens_estimate"] >= 15000
        assert ask(acquire(pool, rule)) == "ZEBRA"
        assert not asb.added[-1]["developer_instructions"]
        assert ask(acquire(pool, "OTTER")) == "OTTER"
        held.clear()
        s.last_context = {"compactions": 1}
        assert ask(s) == "OTTER"
        assert ask(acquire(pool, "OTTER", fresh=True)) == "OTTER"
    finally:
        pool.close()


@pytest.mark.parametrize("path", ["responses", "chat/completions", "messages"])
def test_gateway(tmp_path, path):
    server = Harness(tmp_path)
    scripted(server.asb)
    try:
        body = {"model": MODEL, "stream": False}
        user = {"role": "user", "content": "test"}
        if path == "responses":
            body.update(input=[user], instructions="ZEBRA")
        elif path == "messages":
            body.update(messages=[user], system="ZEBRA", max_tokens=32)
        else:
            body.update(messages=[{"role": "system", "content": "ZEBRA"}, user])
        response = server.post("/v1/" + path, body, {"anthropic-version": "2023-06-01"})
        assert response.status_code == 200, response.text
        assert "ZEBRA" in response.text and "ignored" not in response.text
        assert response.headers["x-dot-bridge-instructions"] == "message"
        assert server.asb.added[-1]["developer_instructions"].count("ZEBRA") == 1
    finally:
        server.stop()


def test_empty_admission_is_not_delivery(tmp_path):
    asb = FakeAsb()
    asb.add_user_message = lambda *args, **kwargs: {}
    pool = make_pool(tmp_path, FakeBackend(), asb)
    try:
        session = acquire(pool, "ZEBRA")
        with pytest.raises(BridgeError) as error:
            session.start_turn("test", **OPTIONS)
        assert error.value.code == "instructions_unconfirmed"
        assert "ZEBRA" in session._turn_fields()["developer_instructions"]
    finally:
        pool.close()


def test_one_format_and_legacy_file():
    assert "```" not in agent_spec.FILE_EXAMPLE
    assert extract_files(agent_spec.FILE_EXAMPLE) == [("hello.py", "print(1)\n"), ("b.bin", b"\0")]
    assert extract_files("```file c.txt\nlegacy\n```") == [("c.txt", "legacy\n")]
    assert not extract_files("```file c.txt extra\nnot a file\n```")


def test_adoption_and_recovery(tmp_path):
    asb = FakeAsb()
    held = scripted(asb)
    first = make_pool(tmp_path, FakeBackend(), asb)
    worker = acquire(first, "ZEBRA")
    assert ask(worker) == "ZEBRA"
    first.close(keep_adoptable=True)
    second = make_pool(tmp_path, FakeBackend(), asb)
    try:
        held.clear()
        adopted = acquire(second, "ZEBRA")
        assert worker.thread_id == adopted.thread_id
        assert ask(adopted) == "ZEBRA"
        adopted._turn._driver.signals["reattached"] = 1
        held.clear()
        assert ask(adopted) == "ZEBRA"
    finally:
        second.close()


def test_failed_dispatch_and_compaction_without_usage(tmp_path):
    asb = FakeAsb()
    held = scripted(asb)
    pool = make_pool(tmp_path, FakeBackend(), asb)
    try:
        s = acquire(pool, "ZEBRA")
        asb.add_error = BridgeError("lost")
        with pytest.raises(BridgeError) as caught:
            ask(s)
        assert caught.value.details["instructions"] == "unconfirmed"
        asb.add_error = None
        answer = asb.script
        asb.script = lambda t, v, x: [
            notif("itemCompleted", threadId=t, turnId=v, item={"contextCompaction": {}}),
            *answer(t, v, x),
        ]
        assert ask(s) == "ZEBRA"
        held.clear()
        assert ask(s) == "ZEBRA"
    finally:
        pool.close()


def test_managed_policy(monkeypatch, tmp_path):
    from test_cloud_env import EnvAsb

    from dot_bridge.cloud_env import MANAGED_PREAMBLE, EnvironmentSpec

    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    asb = EnvAsb()
    scripted(asb)
    pool = make_pool(tmp_path, FakeBackend(), asb)
    try:
        for writes, expected in [(True, "/workspace is writable"), (False, "read-only")]:
            s = acquire(pool, "OTTER", environment=EnvironmentSpec("managed", allow_writes=writes))
            assert ask(s) == "OTTER"
            text = asb.added[-1]["developer_instructions"]
            assert text.count(MANAGED_PREAMBLE) == text.count("OTTER") == 1
            assert expected in text
        assert len(asb.forks) == 1
    finally:
        pool.close()


def test_hedge_spare_gets_full_rules(tmp_path):
    import threading
    import time

    asb = FakeAsb()
    scripted(asb)
    pool = make_pool(tmp_path, FakeBackend(), asb, spares=1)
    try:
        primary = acquire(pool, "OTTER")
        assert ask(primary) == "OTTER"
        deadline = time.monotonic() + 5
        while not pool.spare_status()["ready"] and time.monotonic() < deadline:
            time.sleep(0.01)
        spare = pool.acquire_spare(
            "gw1:hedge:" + "a" * 32, primary=primary, deadline=deadline, cancel=threading.Event()
        )
        assert spare and ask(spare) == "OTTER"
        assert asb.added[-1]["developer_instructions"] == asb.added[0]["developer_instructions"]
    finally:
        pool.close()


def test_bound_gateway_and_change(tmp_path):
    server = Harness(tmp_path)
    scripted(server.asb)
    try:
        history = []
        for i, (rule, route) in enumerate([("ZEBRA", "message"), ("ZEBRA", "retained"), ("OTTER", "message")]):
            history.append({"role": "user", "content": f"question {i}"})
            r = server.post(
                "/v1/responses", {"model": MODEL, "input": history, "instructions": rule}, {"session-id": "bound"}
            )
            assert r.status_code == 200
            assert r.json()["output_text"] == rule
            assert r.headers["x-dot-bridge-instructions"] == route
            history.extend(r.json()["output"])
        assert len(server.asb.forks) == 1
        assert not server.asb.added[1]["developer_instructions"]
    finally:
        server.stop()


def omit_receipt(asb):
    add = asb.add_user_message

    def submit(thread, text, **fields):
        reply = add(thread, text, **fields)
        asb.listed_turns[thread] = [
            dict(id=reply["turn"]["id"], status="in_progress", clientUserMessageId=fields["client_user_message_id"])
        ]
        return {}

    asb.add_user_message = submit


def test_gateway_missing_admission(tmp_path):
    server = Harness(tmp_path)
    scripted(server.asb)
    omit_receipt(server.asb)
    try:
        r = server.post("/v1/responses", {"model": MODEL, "input": "test", "instructions": "ZEBRA"})
        assert r.status_code == 200 and "ZEBRA" in r.text
        assert r.headers["x-dot-bridge-instructions"] == "unverified"
        assert len(server.asb.added) == 1
    finally:
        server.stop()


def test_active_steer_after_compaction(tmp_path):
    from dot_bridge.activity import Steering

    asb = FakeAsb()
    asb.script = lambda *_: []
    pool = make_pool(tmp_path, FakeBackend(), asb)
    calls = []
    try:
        s = acquire(pool, "ZEBRA")
        h = s.start_turn("question", **OPTIONS)
        control = Steering()
        control.bind(h)

        def steer(thread, text, **kwargs):
            calls.append(kwargs)
            return {
                "turn": {"id": h.turn_id},
                "admissionOutcome": "ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_STEERED",
            }

        asb.add_user_message = steer
        assert control.send("more") == "steered"
        assert "developer_instructions" not in calls[-1]
        cost = h.signals["instruction_tokens_estimate"]
        h._driver._on_compacted()
        assert control.send("more") == "steered"
        assert calls[-1]["developer_instructions"].count("ZEBRA") == 1
        assert h.signals["instruction_tokens_estimate"] == 2 * cost
        asb.feed(s.thread_id).put(done(s.thread_id, h.turn_id))
        drain(h)
    finally:
        pool.close()


def test_wire_drops_field(monkeypatch):
    from unittest.mock import Mock

    from dot_bridge import asb

    upstream = Mock()
    monkeypatch.setattr(asb, "_optional_turn_fields", lambda **kwargs: {})
    with pytest.raises(BridgeError) as caught:
        asb.AsbClient.add_user_message(upstream, "id", "test", developer_instructions="ZEBRA")
    assert caught.value.code == "instructions_not_delivered"
    assert not upstream.unary.called


def test_mcp_answer_and_follow_up(dispatcher):
    from test_fix_f import tool, wait_ready

    server, bundle = dispatcher
    asb = bundle.asb
    held = {}

    def answer(thread, turn, text):
        sent = asb.added[-1]["developer_instructions"]
        if sent:
            held[thread] = sent
        delta = "yes" if agent_spec.QUESTION_RULE in held.get(thread, "") else "no"
        return [notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta=delta), done(thread, turn)]

    asb.script = answer
    for n, action in enumerate(["spawn", "send"], 1):
        tool(server, action, name="helper", **({"prompt": "one"} if n == 1 else {"message": "two"}))
        wait_ready(server, ["helper"])
        data = tool(server, "result", name="helper", turn=n, verbose=True)["structuredContent"]
        assert data["text"] == "yes"
        info = data["settings"]["confirmed"]["helper"]
        assert info["instructions"] == ("message" if n == 1 else "retained")
    assert not asb.added[1]["developer_instructions"]


def test_mcp_no_receipt(dispatcher):
    from test_fix_f import tool, wait_ready

    server, bundle = dispatcher
    scripted(bundle.asb)
    omit_receipt(bundle.asb)
    tool(server, "spawn", name="helper", prompt="one")
    wait_ready(server, ["helper"])
    data = tool(server, "result", name="helper", verbose=True)["structuredContent"]
    assert data["status"] == "completed" and data["text"]
    assert data["settings"]["confirmed"]["helper"]["instructions"] == "unverified"


def test_gateway_transport_refusal(tmp_path):
    from dot_bridge.errors import AsbRpcError

    server = Harness(tmp_path)
    server.asb.add_error = AsbRpcError("invalid", status_code=400, rpc_code="INVALID_ARGUMENT")
    try:
        r = server.post("/v1/responses", {"model": MODEL, "input": "test", "instructions": "ZEBRA"})
        assert r.status_code == 400
        assert r.headers["x-dot-bridge-instructions"] == "not_delivered"
    finally:
        server.stop()


def test_canary_default_and_missing_field(tmp_path):
    from unittest.mock import Mock

    from dot_bridge.acceptance import Report
    from dot_bridge.asb import AsbClient

    assert Report().instruction_canaries == {"gateway": "not run", "mcp": "not run"}
    upstream = Mock()
    upstream.unary.return_value = {"clientUserMessageId": "different"}
    with pytest.raises(BridgeError) as error:
        AsbClient.add_user_message(upstream, "thread", "hi", developer_instructions="rule")
    assert error.value.code == "instructions_unconfirmed"


def test_mixed_developer_content_has_one_text_copy(tmp_path):
    from test_w3_d import flat, msg, picture

    server = Harness(tmp_path)
    scripted(server.asb)
    try:
        body = {"model": MODEL, "input": [msg("ZEBRA", picture(), "OTTER", role="developer"), "ask"]}
        r = server.post("/v1/responses", body)
        assert r.status_code == 200
        sent = server.asb.added[-1]
        rendered = flat(sent["text"])
        assert "<image>" in rendered
        for marker in ("ZEBRA", "OTTER"):
            assert marker not in rendered
            assert sent["developer_instructions"].count(marker) == 1
    finally:
        server.stop()


def test_late_chat_system_message(tmp_path):
    server = Harness(tmp_path)
    scripted(server.asb)
    try:
        messages = [
            {"role": "user", "content": "prior"},
            {"role": "assistant", "content": "answer"},
            {"role": "system", "content": "OTTER"},
            {"role": "user", "content": "question"},
        ]
        r = server.post("/v1/chat/completions", {"model": MODEL, "messages": messages})
        assert r.status_code == 200
        sent = server.asb.added[-1]
        assert sent["developer_instructions"].count("OTTER") == 1 and "OTTER" not in sent["text"]
        assert r.json()["choices"][0]["message"]["content"] == "OTTER"
    finally:
        server.stop()
