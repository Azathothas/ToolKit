# SPDX-License-Identifier: 0BSD
from types import SimpleNamespace
from unittest.mock import Mock

from dot_bridge.workspace import workspace_tools
from dot_bridge.workspace_turn import _merge_usage, run_workspace_turn


def test_nested_usage_changes_shape_and_resumes_accumulation():
    total = {"details": 7, "input_tokens": {"cached": 3}, "outputTokenCount": "unknown"}
    _merge_usage(
        total,
        {
            "details": {"cached_tokens": 2, "ignored": None, "source": "cache"},
            "input_tokens": 5,
            "outputTokenCount": 1.5,
        },
    )
    _merge_usage(
        total,
        {
            "details": {"cached_tokens": 0.5, "source": None},
            "input_tokens": 3,
            "outputTokenCount": 2,
        },
    )
    assert total == {
        "details": {"cached_tokens": 2.5, "source": "cache"},
        "input_tokens": 8,
        "outputTokenCount": 3.5,
    }


def test_booleans_are_never_counted():
    total = {"tokens": 5, "other_tokens": True}
    _merge_usage(total, {"tokens": False, "other_tokens": 3})
    assert total["tokens"] is False
    assert total["other_tokens"] == 3


def test_latest_context_and_metadata_replace_prior_values():
    total = {
        "context": {"tokens": 9, "limit": 100},
        "modelContextTokens": 20,
        "tokens_per_second": 4,
        "tokens": 12,
    }
    _merge_usage(
        total,
        {
            "context": {"tokens": 1},
            "modelContextTokens": 5,
            "tokens_per_second": 6,
            "tokens": None,
        },
    )
    assert total == {
        "context": {"tokens": 1},
        "modelContextTokens": 5,
        "tokens_per_second": 6,
        "tokens": 12,
    }


def test_workspace_turn_completes_after_usage_shape_change(tmp_path):
    specs, handler = workspace_tools(tmp_path, False)

    def run(prompt, *, tool_handler, **kw):
        total = {"details": "pending", "tokens": 4}
        assert tool_handler("workspace_list", {}) == {"entries": []}
        _merge_usage(total, {"details": {"input_tokens": 2}, "tokens": 3})
        return SimpleNamespace(thread_id="thread", status="completed", text="done", usage=total)

    client = Mock()
    client.run_turn.side_effect = run
    result = run_workspace_turn(client, "List files", dynamic_tools=specs, tool_handler=handler)
    client.run_turn.assert_called_once()
    assert result.status == "completed"
    assert result.text == "done"
    assert result.usage == {"details": {"input_tokens": 2}, "tokens": 7}
    client.archive_thread.assert_called_once_with("thread")
