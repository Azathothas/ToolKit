# SPDX-License-Identifier: 0BSD
"""Order terminal events at the Attach queue boundary without sleeps or RPCs."""

import queue
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dot_bridge import asb


@pytest.mark.parametrize(
    "during_get, during_archive, events, expected",
    [
        ("cancel", False, ["turnCompleted"], "cancelled"),
        ("timeout", False, ["turnCompleted"], "timeout"),
        ("both", False, ["turnCompleted"], "cancelled"),
        ("cancel", False, [], "cancelled"),
        (None, True, ["turnCompleted", "turnInterrupted"], "completed"),
        (None, False, ["turnInterrupted", "turnCompleted"], "cancelled"),
        (None, False, ["turnCompleted", "turnCompleted"], "completed"),
        (None, False, ["turnCompleted"], "completed"),
    ],
)
def test_ephemeral_terminal_order(monkeypatch, during_get, during_archive, events, expected):
    cancel = Event()
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(asb, "time", SimpleNamespace(monotonic=clock))

    class RacingQueue(queue.Queue):
        def get(self, *args, **kwargs):
            item = super().get(*args, **kwargs)
            if during_get in ("cancel", "both"):
                cancel.set()
            if during_get in ("timeout", "both"):
                clock.return_value = 10.0
            return item

    monkeypatch.setattr(asb, "queue", SimpleNamespace(Queue=RacingQueue, Empty=queue.Empty))

    streams = []

    def attach(thread_id, *, on_connected, cancel_event, **kwargs):
        streams.append((thread_id, cancel_event))
        on_connected()
        if not during_get:
            yield {"type": "turnCompleted", "threadId": "other-worker", "turnId": "other-turn"}
        for kind in events:
            # A completion names its status; a status-less one is not a success (see test_turn_status).
            status = {"status": "TURN_STATUS_COMPLETED"} if kind == "turnCompleted" else {}
            yield {"type": kind, "threadId": thread_id, "turnId": "turn-1", **status}

    client = object.__new__(asb.AsbClient)
    client.list_items = Mock(return_value={"items": []})
    client.prewarm = Mock(return_value={"threadId": "worker-1"})
    client.attach = attach
    client.add_user_message = Mock(return_value={"turnId": "turn-1"})
    client.interrupt_turn = Mock()
    client.archive_thread = Mock(side_effect=lambda _: cancel.set() if during_archive else None)

    result = client.run_turn("work", ephemeral=True, cancel_event=cancel, timeout=10, archive_after=True)

    assert result.status == expected
    assert (result.thread_id, result.turn_id) == ("worker-1", "turn-1")
    ((thread_id, stream_cancel),) = streams
    assert thread_id == "worker-1" and stream_cancel.is_set()
    assert result.dropped_cross_thread_events == (0 if during_get else 1)
    assert cancel.is_set() == (during_archive or during_get in ("cancel", "both"))
    client.archive_thread.assert_called_once_with("worker-1")
    if during_get:
        client.interrupt_turn.assert_called_once_with("worker-1", turn_id="turn-1")
    else:
        client.interrupt_turn.assert_not_called()
