# SPDX-License-Identifier: 0BSD
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from test_w3_b import Wire
from test_worker_plane import tool_req

from dot_bridge.workspace import workspace_tools
from dot_bridge.workspace_turn import run_workspace_turn


def test_read_write_final_aggregates_usage(tmp_path):
    specs, _ = workspace_tools(tmp_path, True)
    data = [{"text": "hello"}, {"ok": True}]
    handler = Mock(side_effect=data)

    def run(prompt, *, on_thread_ready, tool_handler, dynamic_tools, **kw):
        assert dynamic_tools == specs
        on_thread_ready("t1")
        assert tool_handler("workspace_read", {"path": "a"}) == data[0]
        assert tool_handler("workspace_write", {"path": "b", "text": "hello"}) == data[1]
        return SimpleNamespace(
            thread_id="t1",
            status="completed",
            text="Copied",
            tool_calls=[{"name": "workspace_read"}, {"name": "workspace_write"}],
            usage={"input_tokens": 9, "details": {"cached_tokens": 3}, "context_tokens": 4},
        )

    client = Mock()
    client.run_turn.side_effect = run
    result = run_workspace_turn(client, "Copy a to b", tool_handler=handler, dynamic_tools=specs)
    client.run_turn.assert_called_once()
    assert handler.call_args_list == [
        call("workspace_read", {"path": "a"}),
        call("workspace_write", {"path": "b", "text": "hello"}),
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


@pytest.mark.parametrize(
    "tool, reason", [("workspace_read", ""), ("workspace_list", "Not a directory")], ids=["missing", "not_directory"]
)
def test_file_error_reply_has_no_host_path(tmp_path, tool, reason):
    (tmp_path / "file.txt").write_text("text", encoding="utf-8")
    path = "file.txt" if reason else "missing.txt"
    rpc = Wire()
    rpc.script = lambda thread, turn, _: [tool_req(thread, turn, "r", tool, {"path": path})]
    specs, handler = workspace_tools(tmp_path, False)
    run_workspace_turn(rpc, "Inspect", dynamic_tools=specs, tool_handler=handler, timeout=5)
    (reply,) = rpc.responses
    (item,) = reply["contentItems"]["values"]
    text = item["inputText"]["text"]
    assert reply["success"] is False
    assert tmp_path.name not in text and path not in text
    assert text.startswith("Tool error: " + reason) and text != "Tool error: "
