"""Offline team report tests. SPDX-License-Identifier: 0BSD"""

import io
import json
import sys

import pytest

from dot_bridge.delegate import DelegationRecord
from dot_bridge.team_report import main, team_report


def test_public_snapshots_sorted_and_counted():
    states = [
        "completed",
        "running",
        "failed",
        "cancelled",
        "timeout",
        "queued",
        "incomplete",
        "interrupted",
        "running",
    ]
    records = [
        DelegationRecord(
            f"d{i}",
            "subagent",
            "private",
            None,
            None,
            status=state,
            result_text={0: "Done \u2705", 2: "partial"}.get(i),
            error="bad\n  request" if state == "failed" else None,
        ).to_dict()
        for i, state in enumerate(states)
    ]
    report = team_report(records[::-1])
    assert report == team_report(records)
    assert report["total"] == 9
    assert report["counts"] == {**dict.fromkeys(states, 1), "running": 2}
    expected = [{"id": f"d{i}", "status": state} for i, state in enumerate(states)]
    expected[0]["text_preview"] = "Done \u2705"
    expected[2]["error_preview"] = "bad request"
    assert report["workers"] == expected


def test_only_public_display_fields():
    record = {
        "id": "d1",
        "status": "completed",
        "text": "visible",
        "error": {"debug": "private"},
        "messages": [{"text": "private"}],
        "events": ["private"],
        "reasoning": "private",
        "environment": {"key": "private"},
        "metadata": "private",
        "thread_id": "private",
    }
    assert team_report([record])["workers"] == [{"id": "d1", "status": "completed", "text_preview": "visible"}]
    record.update(status="cancelled", text="partial")
    assert team_report([record])["workers"] == [{"id": "d1", "status": "cancelled"}]


@pytest.mark.parametrize(
    "limit, expected",
    [(0, None), (1, "\u2026"), (4, "\u732b \U0001f43e\u2026"), (5, "\u732b \U0001f43e \u597d")],
)
def test_unicode_limits(limit, expected):
    value = "  \u732b\r\n\U0001f43e\u2028\t\u597d  "
    records = [{"id": "a", "status": "completed", "text": value}, {"id": "b", "status": "failed", "error": value}]
    a, b = team_report(records, preview_limit=limit)["workers"]
    assert a.get("text_preview") == b.get("error_preview") == expected


@pytest.mark.parametrize("raw", ["", "  \n", "[]"])
def test_empty_stdin(raw, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
    assert main() == 0
    assert json.loads(capsys.readouterr().out) == {"total": 0, "counts": {}, "workers": []}


@pytest.mark.parametrize("raw", ["{", "{}", "[null]", '[{"status":"running","id":{"key":"private"}}]'])
def test_invalid_stdin(raw, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
    assert main() == 2
    out, err = capsys.readouterr()
    assert not out and err and "private" not in err
