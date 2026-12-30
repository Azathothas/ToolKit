# SPDX-License-Identifier: 0BSD
import asyncio
from unittest.mock import AsyncMock, Mock

from dot_bridge import machine_rules
from dot_bridge.machine_supervisor import Supervisor


def test_wait_for_a_place_replaces_the_old_window_on_both_sides():
    async def receive():
        stream = asyncio.StreamReader()
        stream.feed_data(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"
            b": dot-bridge waiting\n\n"
            b': dot-bridge limit {"code":"usage_limit_exceeded","retry_at":"2040-01-02T22:27:00Z",'
            b'"waiting_for_credits":"codex"}\n\n'
            b": dot-bridge waiting\n\n"
        )
        stream.feed_eof()
        writer = Mock(drain=AsyncMock())
        relay = object.__new__(Supervisor)
        relay.waiting, relay.tell, relay.note = {}, Mock(), Mock()
        await relay.download(stream, writer, "m", "turn")
        _, _, local = relay.waiting[writer]
        original = relay.tell.call_args_list[0].args[-1]["waiting_since"]
        for notice in (local, relay.tell.call_args.args[-1]):
            row = machine_rules.waiting(original, notice)
            assert notice["waiting_since"] == original
            assert "retry_at" not in row and "limit_code" not in row
            assert row["waiting_for_credits"] == "codex" and "Codex credits" in row["phase"]

    asyncio.run(receive())
