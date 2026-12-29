# SPDX-License-Identifier: 0BSD
"""Findings of the independent review of the instruction delivery."""

from unittest.mock import Mock

import pytest
from test_cloud_env import EnvAsb, EnvironmentSpec
from test_fix25_instructions import MODEL, OPTIONS, acquire, ask, omit_receipt, scripted
from test_provider_bridge import harness as harness
from test_r17_p6 import base as base
from test_r17_p6 import config as config
from test_r17_p6 import gateway as gateway
from test_worker_plane import FakeAsb, FakeBackend, done, make_pool, notif

from dot_bridge.activity import Steering
from dot_bridge.asb import AsbClient
from dot_bridge.errors import BridgeError
from dot_bridge.worker_plane import DotWorkerLimitError

OUTCOME = "ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_"


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/responses"])
def test_an_instruction_update_never_repeats_the_task(harness, path):
    asb = harness.asb
    scripted(asb)
    items = [dict(role="user", content="PROCESS ONCE")]
    key = "messages" if "chat" in path else "input"
    role = "system" if "chat" in path else "developer"

    def post():
        return harness.post(path, {"model": MODEL, key: items}, {"session-id": "bound"})

    assert post().status_code == 200
    items.append(dict(role=role, content="ZEBRA"))
    reply = post()
    assert reply.status_code == 200 and "ZEBRA" in reply.text
    first, second = asb.added
    assert "PROCESS ONCE" in first["text"] and "PROCESS ONCE" not in second["text"]
    assert "ZEBRA" in second["developer_instructions"]


def test_a_running_turn_keeps_its_rights(tmp_path, monkeypatch):
    monkeypatch.setenv("DOT_BRIDGE_CLOUD_ENV_CONFIG", "base")
    asb = EnvAsb()
    asb.script = lambda *args: []
    pool = make_pool(tmp_path, FakeBackend(), asb)
    read_only = EnvironmentSpec("managed")
    writable = EnvironmentSpec("managed", allow_writes=True, network=True)
    try:
        session = acquire(pool, "ZEBRA", environment=read_only)
        handle = session.start_turn("job", **OPTIONS)
        steering = Steering()
        steering.bind(handle)
        with pytest.raises(BridgeError) as error:
            acquire(pool, "ZEBRA", environment=writable)
        assert error.value.code == "busy" and session.environment == read_only
        assert acquire(pool, "ZEBRA", environment=read_only) is session
        sent = []

        def steer(thread, text, **fields):
            sent.append(fields)
            return {"turn": {"id": handle.turn_id}, "admissionOutcome": OUTCOME + "STEERED"}

        asb.add_user_message = steer
        assert steering.send("more") == "steered"
        assert sent[0]["sandbox_policy"] == read_only.sandbox_policy()
        assert "/workspace is writable" not in sent[0].get("developer_instructions", "")
        asb.feed(session.thread_id).put(done(session.thread_id, handle.turn_id))
        assert handle.wait(5)
        assert acquire(pool, "ZEBRA", environment=writable).environment == writable
    finally:
        pool.close()


def test_a_reply_without_identity_keeps_the_answer(harness):
    asb = harness.asb
    scripted(asb)
    omit_receipt(asb)
    reply = harness.post("/v1/responses", dict(model=MODEL, input="work", instructions="OTTER"))
    assert reply.status_code == 200 and "OTTER" in reply.text
    assert reply.headers["x-dot-bridge-instructions"] == "unverified" and len(asb.added) == 1


def test_an_unnamed_turn_is_no_proof_of_retention(tmp_path):
    asb = FakeAsb()
    pool = make_pool(tmp_path, FakeBackend(), asb)

    def submit(thread, text, **fields):
        asb.feed(thread).put(notif("itemAgentMessageDelta", threadId=thread, turnId="seen", delta="answer"))
        asb.feed(thread).put(done(thread, "seen"))
        asb.listed_turns[thread] = [dict(id="seen", clientUserMessageId=fields["client_user_message_id"])]
        return {"admissionOutcome": OUTCOME + "QUEUED", "queuedSubmission": {"id": "queued"}}

    asb.add_user_message = submit
    try:
        session = acquire(pool, "ZEBRA")
        assert ask(session) == "answer"
        assert session.confirmed["instructions"] == "unverified"
        assert "ZEBRA" in session._turn_fields()["developer_instructions"]
    finally:
        pool.close()


@pytest.mark.parametrize("fits", [True, False])
def test_a_failover_never_drops_history(gateway, fits):
    add, calls = gateway.asb.add_user_message, []

    def reject(*args, **fields):
        calls.append(1)
        if len(calls) == 1:
            raise DotWorkerLimitError("quota", status_code=429, rpc_code="RESOURCE_EXHAUSTED")
        return add(*args, **fields)

    gateway.asb.add_user_message = reject
    gateway.config["transcript_window_share"] = 0.05
    gateway.restart()
    turns = [
        # A history that moves may fill the window of 128,000 tokens, not more.
        dict(role="user", content="EARLY" + "a" * (20_000 if fits else 400_000)),
        dict(role="assistant", content="ok"),
        dict(role="user", content="end"),
    ]
    body = dict(model=MODEL, context_window=128000, instructions="short", input=turns)
    reply = gateway.post("/v1/responses", body, {"thread-id": "x"})
    if not fits:
        assert reply.status_code >= 400 and len(calls) == 1, reply.text[:300]
        return
    assert reply.status_code == 200 and "EARLY" in gateway.asb.added[-1]["text"]
    assert reply.headers["x-dot-bridge-profile-failover"] == "1"


def test_a_duplicate_never_stops_the_first_submission(tmp_path):
    asb = FakeAsb()
    pool = make_pool(tmp_path, FakeBackend(), asb)
    asb.add_user_message = lambda *args, **fields: {
        "turn": {"id": "original"},
        "admissionOutcome": OUTCOME + "DUPLICATE",
    }
    try:
        with pytest.raises(BridgeError) as error:
            ask(acquire(pool, "ZEBRA"))
        assert error.value.code == "admission_unknown" and asb.interrupts == []
        asb.add_user_message = lambda *args, **fields: {"turn": {"id": "new"}, "admissionOutcome": OUTCOME + "OTHER"}
        with pytest.raises(BridgeError):
            ask(acquire(pool, "ZEBRA"))
        assert asb.interrupts == ["new"]
    finally:
        pool.close()


def test_a_mismatched_receipt_still_fails_closed():
    upstream = Mock()
    upstream.unary.return_value = {"clientUserMessageId": "different"}
    with pytest.raises(BridgeError) as error:
        AsbClient.add_user_message(upstream, "thread", "hi", developer_instructions="rule")
    assert error.value.code == "instructions_unconfirmed"
