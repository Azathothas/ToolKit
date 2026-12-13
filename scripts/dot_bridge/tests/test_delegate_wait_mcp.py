"""Tests for dot_delegate_wait_any MCP helper.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

from concurrent.futures import CancelledError
from threading import Event
from unittest.mock import Mock

import pytest

from dot_bridge.errors import ValidationError
from dot_bridge.mcp_stdio import _delegate_wait_any


def test_ready_and_compact_report() -> None:
    manager = Mock()
    records = {
        "b": {"id": "b", "status": "running", "text": "partial"},
        "a": {"id": "a", "status": "completed", "text": "done " * 100},
    }

    def status(worker_id: str, *, wait: bool) -> dict[str, str]:
        assert wait is False
        return records[worker_id]

    manager.status.side_effect = status
    result = _delegate_wait_any(manager, {"ids": ["b", "a", "b"]}, Event())
    assert result["ready"] == records["a"]
    assert result["remaining"] == ["b"]
    report = result["report"]
    assert report["total"] == 2
    assert report["counts"] == {"completed": 1, "running": 1}
    assert len(report["workers"][0]["text_preview"]) == 160
    assert report["workers"][1] == {"id": "b", "status": "running"}
    manager.cancel.assert_not_called()


def test_default_poll() -> None:
    manager = Mock()
    manager.status.return_value = {"id": "a", "status": "queued"}
    stop = Mock(spec=Event)
    stop.is_set.return_value = False
    result = _delegate_wait_any(manager, {"ids": ["a"]}, stop)
    assert result["ready"] is None
    assert result["remaining"] == ["a"]
    assert result["report"]["counts"] == {"queued": 1}
    stop.wait.assert_not_called()


def test_cancel_during_bounded_wait() -> None:
    manager = Mock()
    manager.status.return_value = {"id": "a", "status": "running"}
    stop = Mock(spec=Event)
    stop.is_set.return_value = False
    stop.wait.return_value = True
    with pytest.raises(CancelledError):
        _delegate_wait_any(manager, {"ids": ["a"], "timeout": 120}, stop)
    assert 0 < stop.wait.call_args.args[0] <= 0.1
    manager.cancel.assert_not_called()


@pytest.mark.parametrize("ids", [None, [], "a", [""], [" "], [1], ["a"] * 33])
def test_invalid_ids(ids: object) -> None:
    with pytest.raises(ValidationError):
        _delegate_wait_any(Mock(), {"ids": ids}, Event())


@pytest.mark.parametrize("timeout", [-1, 121, True, "1", None, float("nan"), float("inf")])
def test_invalid_timeout(timeout: object) -> None:
    with pytest.raises(ValidationError):
        _delegate_wait_any(Mock(), {"ids": ["a"], "timeout": timeout}, Event())
