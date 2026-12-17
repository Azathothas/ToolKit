# SPDX-License-Identifier: 0BSD
"""Room send, reconciliation and accounting regressions."""

from concurrent.futures import CancelledError
from threading import Event
from unittest.mock import Mock

import httpx
import pytest
from test_room_transport import DOT, ROOM, FakeRoom

from dot_bridge import delegate
from dot_bridge.backend import DotsBackendClient, RoomSendUncertainError
from dot_bridge.errors import BridgeError


def run(room, event=None):
    return delegate.run_room_turn(
        room,
        dot_obj=DOT,
        room_id=ROOM,
        text="test",
        timeout=10,
        use_live=False,
        cancel_event=event,
        idempotency_key="retry",
    )


def test_r01_cancelled_lookup_never_posts(tmp_path):
    room = FakeRoom(tmp_path)
    event = Event()
    room.find_message_by_request_id = Mock(side_effect=lambda *a: event.set())
    room.send_message = Mock(side_effect=AssertionError("posted after cancellation"))
    with pytest.raises(CancelledError):
        run(room, event)
    room.send_message.assert_not_called()


def test_r01_cancel_during_reconciliation_stops_wait_and_repost(tmp_path, monkeypatch):
    room = FakeRoom(tmp_path)
    event = Event()
    monkeypatch.setattr(delegate, "RECONCILE_DELAY", 0.01)
    room.find_message_by_request_id = Mock(return_value=None)
    event.wait = Mock(side_effect=lambda delay: event.set() or True)
    room.send_message = Mock(side_effect=[RoomSendUncertainError("lost"), BridgeError("refused")])
    with pytest.raises(RoomSendUncertainError):
        run(room, event)
    assert room.send_message.call_count == 1 and event.is_set()
    assert delegate.AbandonedRegistry(tmp_path).get(ROOM)


@pytest.mark.parametrize("body", [b"invalid", b"[]", b"null"])
def test_r02_malformed_success_is_uncertain(tmp_path, body):
    room = FakeRoom(tmp_path)
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body))) as client:
        backend = DotsBackendClient(room.auth, http_client=client)
        backend.resolve_dot = room.resolve_dot
        with pytest.raises(RoomSendUncertainError):
            backend.send_message("test", dot_name="test")


def test_r02_inconclusive_lookup_preserves_uncertainty_without_repost(tmp_path, monkeypatch):
    monkeypatch.setattr(delegate, "RECONCILE_DELAY", 0)
    room = FakeRoom(tmp_path)
    room.send_message = Mock(side_effect=[RoomSendUncertainError("lost"), BridgeError("refused")])
    with pytest.raises(RoomSendUncertainError):
        run(room)
    assert room.send_message.call_count == 1
    assert delegate.AbandonedRegistry(tmp_path).get(ROOM)


@pytest.mark.parametrize("websocket", [False, True])
def test_r03_no_read_after_cutoff(tmp_path, monkeypatch, websocket):
    from dot_bridge import ws

    room = FakeRoom(tmp_path)
    clock = [10.0]
    cutoffs = []

    def read(*args, **kw):
        cutoffs.append(kw.get("deadline"))
        return []

    room.read_all_after = read
    monkeypatch.setattr(ws.time, "monotonic", lambda: clock[0])

    def advance(*args, **kwargs):
        clock[0] = 11.0
        return []

    client = Mock()
    client.stream_events.side_effect = advance
    for wait in (1, 0):
        ws.wait_for_dot_reply(
            room,
            dot=DOT,
            room_id=ROOM,
            after="message",
            wait_seconds=wait,
            ws_client=client,
            use_websocket=websocket,
            sleep_fn=advance,
        )
    assert cutoffs == [11, None]


@pytest.mark.parametrize("project", [False, True])
def test_r04_room_exchange_is_classified_after_tool_parsing(tmp_path, monkeypatch, project):
    import json

    from provider_harness import CATALOG, Harness

    from dot_bridge import sessions, ws
    from dot_bridge.analytics import AnalyticsLedger, _aggregate_bucket

    h = Harness(tmp_path, force_plane="room")
    room = FakeRoom(h.home)
    ledger = AnalyticsLedger(h.home)
    h.bundle.ledger = ledger
    h.bundle.delegates = delegate.DelegationManager(room, Mock(), ledger=ledger)
    resolver = Mock()
    resolver.get_catalog.return_value = []
    resolver.resolve.return_value = (CATALOG[0]["slug"], "high", None)
    h.bundle.sessions = sessions.ProjectSessionManager(
        room, Mock(), ledger=ledger, model_resolver=resolver, ws_client=Mock()
    )

    def result(backend, *, text, **kwargs):
        reply = "done"
        if "lookup" in text:
            envelope = json.loads(text.splitlines()[-1])
            if envelope["tools"]:
                reply = json.dumps(dict(request=envelope["request"], tool="lookup", arguments={}))
        return ws.RoomTurnResult("completed", True, "message", messages=[{"text": reply}])

    monkeypatch.setattr(delegate, "run_room_turn", result)
    monkeypatch.setattr(sessions, "run_room_turn", result)
    try:
        base = {"model": CATALOG[0]["slug"]}
        if project:
            base["project_id"] = "project"
        first = h.post("/v1/responses", dict(base, input="question", tools=[dict(type="function", name="lookup")]))
        assert first.status_code == 200
        call = first.json()["output"][0]
        assert call["type"] == "function_call"
        answer = dict(type="function_call_output", call_id=call["call_id"], output="yes")
        second = h.post("/v1/responses", dict(base, input=[answer], previous_response_id=first.json()["id"]))
        assert second.status_code == 200
        rows = ledger.read_records()
        summary = _aggregate_bucket(rows)
        assert (summary["http_exchanges"], summary["tool_pauses"], summary["turns"]) == (2, 1, 1)
        assert all(r["estimated_tokens"] for r in rows)
    finally:
        h.stop()


@pytest.mark.parametrize("body", [b"", b"{}", b'{"id":42}'])
def test_r02_empty_or_invalid_receipts_are_uncertain(tmp_path, body):
    room = FakeRoom(tmp_path)
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=body))) as client:
        backend = DotsBackendClient(room.auth, http_client=client)
        backend.resolve_dot = room.resolve_dot
        with pytest.raises(RoomSendUncertainError):
            backend.send_message("test", dot_name="test")


def test_f15_direct_room_refuses_priority_before_resolving_target(tmp_path):
    room = FakeRoom(tmp_path)
    room.resolve_dot = Mock(side_effect=AssertionError("Unexpected room lookup"))
    mgr = delegate.DelegationManager(room, Mock())
    with pytest.raises(BridgeError) as error:
        mgr.delegate("test", mode="room", service_tier="priority")
    assert error.value.code == "unsupported_service_tier"
    room.resolve_dot.assert_not_called()


def test_r02_cancelled_delegation_keeps_uncertainty_code(tmp_path, monkeypatch):
    room = FakeRoom(tmp_path)
    mgr = delegate.DelegationManager(room, Mock())

    def cancel_during_send(*args, cancel_event, **kwargs):
        cancel_event.set()
        raise RoomSendUncertainError("Unconfirmed delivery")

    monkeypatch.setattr(delegate, "run_room_turn", cancel_during_send)
    result = mgr.delegate("test", mode="room", wait=True, timeout=5)
    assert result.get("error_code") == "room_send_uncertain"


def test_r02_malformed_reconciliation_page_preserves_request(tmp_path):
    room = FakeRoom(tmp_path)
    room.find_message_by_request_id = Mock(side_effect=[None, ValueError("invalid response")])
    room.send_message = Mock(side_effect=RoomSendUncertainError("lost"))
    with pytest.raises(RoomSendUncertainError):
        run(room)
    assert room.send_message.call_count == 1
    assert delegate.AbandonedRegistry(tmp_path).get(ROOM)
