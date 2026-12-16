# SPDX-License-Identifier: 0BSD
"""A turn with more than one page of items is recovered in full. A broken page sequence is refused."""

from unittest.mock import Mock

import pytest

from dot_bridge.asb import HISTORY_PAGES, AsbClient, AsbRpcError, scoped_items

THREAD, TURN = "thread", "turn"


def entry(number):
    return {"item": {"commandExecution": {"id": f"c{number}", "command": "true"}}, "turnId": TURN}


def answer(text):
    return {"item": {"agentMessage": {"id": "answer", "phase": "final_answer", "text": text}}, "turnId": TURN}


def pages(items, *, size=200):
    """A service that pages like ListItems: opaque cursors, `nextCursor` only while items remain."""

    def list_items(thread, *, turn_id, limit, cursor=None):
        assert (thread, turn_id) == (THREAD, TURN)
        start = int(cursor.removeprefix("at-")) if cursor else 0
        end = start + min(limit, size)
        more = {"nextCursor": f"at-{end}"} if end < len(items) else {}
        return {"data": {"values": items[start:end]}, **more}

    return Mock(list_items=Mock(side_effect=list_items))


@pytest.mark.parametrize(("count", "calls"), [(1, 1), (200, 1), (201, 2), (401, 3), (1000, 5)])
def test_every_page_is_read_in_order(count, calls):
    items = [*map(entry, range(count - 1)), answer("TAIL")]
    service = pages(items)
    assert scoped_items(service, THREAD, TURN) == items
    assert service.list_items.call_count == calls


def test_the_cursor_reaches_the_service():
    rpc = AsbClient.__new__(AsbClient)
    rpc.unary = Mock(return_value={"data": {"values": []}})
    rpc.list_items(THREAD, turn_id=TURN, limit=200, cursor="next")
    assert rpc.unary.call_args.args[1] == {"threadId": THREAD, "turnId": TURN, "limit": 200, "cursor": "next"}


def test_one_page_calls_keep_their_shape():
    service = Mock(list_items=Mock(return_value={"items": [entry(1)]}))
    scoped_items(service, THREAD, TURN)
    service.list_items.assert_called_once_with(THREAD, turn_id=TURN, limit=200)


@pytest.mark.parametrize(
    "replies",
    [
        pytest.param(
            [{"items": [entry(1)], "nextCursor": "a"}, {"items": [entry(2)], "nextCursor": "a"}], id="repeated"
        ),
        pytest.param([{"items": [], "nextCursor": "a"}], id="empty page with a cursor"),
        pytest.param([{"items": [entry(1)], "nextCursor": {"x": 1}}], id="cursor is no text"),
        pytest.param([{"items": [entry(1)], "nextCursor": "a", "data": {"next_cursor": "b"}}], id="two cursors"),
        pytest.param([{"items": [entry(1)], "nextCursor": "a"}, {"items": [entry(1)]}], id="item on two pages"),
        pytest.param([{"items": [entry(1)], "nextCursor": "a"}, {"items": [entry(2)], "turnId": "other"}], id="scope"),
        pytest.param([{"items": [entry(1)], "nextCursor": "a"}, {"items": "x"}], id="malformed second page"),
    ],
)
def test_a_broken_sequence_releases_nothing(replies):
    with pytest.raises(AsbRpcError, match="Incomplete item history"):
        scoped_items(Mock(list_items=Mock(side_effect=replies)), THREAD, TURN)


def test_endless_pages_stop():
    numbers = iter(range(10**6))

    def list_items(*args, **kwargs):
        n = next(numbers)
        return {"items": [entry(n)], "nextCursor": f"at-{n}"}

    service = Mock(list_items=Mock(side_effect=list_items))
    with pytest.raises(AsbRpcError, match="Incomplete item history"):
        scoped_items(service, THREAD, TURN)
    assert service.list_items.call_count == HISTORY_PAGES


@pytest.mark.parametrize("count", [200, 201, 650])
def test_a_long_turn_is_recovered_after_the_stream_is_lost(count):
    client = object.__new__(AsbClient)
    client.list_turns = lambda *a, **kw: {"turns": [{"id": TURN, "status": "completed"}]}
    client.list_items = pages([*map(entry, range(count - 1)), answer("TAIL")]).list_items
    found = client._try_recover_completed_turn(THREAD, TURN, propagate_error=True, verify_history=True)
    assert found[0] == "completed" and found[1] == "TAIL"
