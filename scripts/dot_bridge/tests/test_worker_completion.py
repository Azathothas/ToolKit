# SPDX-License-Identifier: 0BSD
import json
from threading import Event
from unittest.mock import Mock

import pytest

from dot_bridge.asb import AsbClient
from dot_bridge.delegate import DelegationManager
from dot_bridge.result_recovery import recover_result
from dot_bridge.wait_any import wait_any
from dot_bridge.ws import RoomTurnResult


@pytest.mark.parametrize("eof", [False, True])
def test_final_snapshot(eof):
    turn = {
        "id": "u",
        "status": "TURN_STATUS_COMPLETED",
        "items": {
            "values": [
                {"agentMessage": {"text": "draft"}},
                {
                    "role": "assistant",
                    "content": [
                        {"text": "a"},
                        {"type": "reasoning", "text": "hidden"},
                        {"type": "output_text", "text": "b"},
                    ],
                },
                {"role": "user", "text": "prompt"},
                {"type": "reasoning", "text": "private"},
            ]
        },
    }
    events = [
        {"type": "textDelta", "turnId": "u", "delta": "draft"},
        {"type": "turnCompleted", "turn": turn},
    ]
    assert recover_result(map(json.dumps, events))["text"] == "ab"

    def attach(thread_id, *, on_connected, **kwargs):
        on_connected()
        yield from events[:1] if eof else events

    client = AsbClient(Mock(), http_client=Mock(), user_agent="test")
    client.attach = attach
    client.prewarm = Mock(return_value={"threadId": "t"})
    client.add_user_message = Mock(return_value={"turnId": "u"})
    client.list_turns = Mock(return_value={"data": {"values": [turn]}})
    result = client.run_turn("task", ephemeral=not eof)
    assert (result.status, result.text) == ("completed", "ab")
    assert client.list_turns.call_count == int(eof)


@pytest.mark.parametrize("pending,expected", [("final", "final"), ("  ", "draft")])
def test_pending_message_after_snapshot(pending, expected):
    events = [
        {"type": "itemCompleted", "turnId": "u", "item": {"agentMessage": {"text": "draft"}}},
        {"type": "textDelta", "turnId": "u", "delta": pending},
        {"type": "turnCompleted", "turn": {"id": "u", "status": "TURN_STATUS_COMPLETED"}},
    ]
    assert recover_result(map(json.dumps, events))["text"] == expected

    def attach(thread_id, *, on_connected, **kwargs):
        on_connected()
        yield from events

    client = AsbClient(Mock(), http_client=Mock(), user_agent="test")
    client.attach = attach
    client.prewarm = Mock(return_value={"threadId": "t"})
    client.add_user_message = Mock(return_value={"turnId": "u"})
    result = client.run_turn("task", ephemeral=True)
    assert (result.status, result.text) == ("completed", expected)


def test_room_ledger_failure(monkeypatch):
    entered, release = Event(), Event()

    def record(**kwargs):
        entered.set()
        release.wait(5)
        raise OSError("ledger unavailable")

    backend, ledger = Mock(), Mock()
    backend.resolve_dot.return_value = ({"id": "d", "name": "D"}, "r")
    backend.send_message.return_value = {"message_id": "m"}
    ledger.record_turn.side_effect = record
    monkeypatch.setattr(
        "dot_bridge.delegate.run_room_turn",
        Mock(
            return_value=RoomTurnResult(
                status="completed", complete=True, message_id="m", messages=[{"role": "assistant", "text": "ok"}]
            )
        ),
    )
    manager = DelegationManager(backend, Mock(), ledger=ledger)
    key = manager.delegate("task", mode="room", dot="D", wait=False)["id"]
    try:
        assert entered.wait(2)
        assert wait_any(manager, [key], timeout=0) == (None, (key,))
    finally:
        release.set()
    result, remaining = wait_any(manager, [key], timeout=2)
    assert not remaining
    assert result["status"] == "completed"
    assert result["text"] == "ok"
    assert result["finished_at"] is not None
    assert manager.status(key, wait=True, timeout=2) == result
