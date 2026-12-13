# SPDX-License-Identifier: 0BSD
import json
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from dot_bridge.workspace_turn import run_workspace_turn


def test_read_write_final_aggregates_usage():
    def turn(reply, tokens):
        return SimpleNamespace(
            thread_id="t1",
            status="completed",
            text=json.dumps(reply),
            usage={"input_tokens": tokens, "details": {"cached_tokens": 1}, "context_tokens": tokens},
        )

    read = {"tool": "workspace_read", "args": {"path": "a"}}
    write = {"tool": "workspace_write", "args": {"path": "b", "text": "hello"}}
    client = Mock()
    client.run_turn.side_effect = [turn(read, 2), turn(write, 3), turn({"final": "Copied"}, 4)]
    data = [{"text": "hello"}, {"ok": True}]
    handler = Mock(side_effect=data)

    result = run_workspace_turn(
        client,
        "Copy a to b",
        tool_handler=handler,
        dynamic_tools=[{"name": "workspace_read"}, {"name": "workspace_write"}],
    )

    assert handler.call_args_list == [
        call("workspace_read", {"path": "a"}),
        call("workspace_write", {"path": "b", "text": "hello"}),
    ]
    turns = client.run_turn.call_args_list
    assert [c.kwargs["thread_id"] for c in turns] == [None, "t1", "t1"]
    assert [json.loads(c.args[0]) for c in turns[1:]] == [
        {"tool_result": {"tool": "workspace_read", "data": data[0]}},
        {"tool_result": {"tool": "workspace_write", "data": data[1]}},
    ]
    assert result.text == "Copied"
    assert result.tool_calls == [{"name": "workspace_read"}, {"name": "workspace_write"}]
    assert result.usage == {
        "input_tokens": 9,
        "details": {"cached_tokens": 3},
        "context_tokens": 4,
    }
    client.archive_thread.assert_called_once_with("t1")


def test_archives_thread_when_client_raises_after_ready():
    def fail(prompt, *, on_thread_ready, **kwargs):
        on_thread_ready("t2")
        raise RuntimeError("client failed")

    client = Mock()
    client.run_turn.side_effect = fail
    with pytest.raises(RuntimeError, match="client failed"):
        run_workspace_turn(client, "Read a", dynamic_tools=[], tool_handler=None)
    client.archive_thread.assert_called_once_with("t2")
